"""schema.py — Phase 1 L1/L2/vocab SQLite DDL, l2_extractions_fts, and L3 view.

Supports both repository layout (core/ingest + core/semantic) and WIN deploy layout
(<REENG_DATA>/bin + <REENG_DATA>/bin/semantic).
"""
from __future__ import annotations

import json
import sqlite3
import time

import reeng_fts as rfts

SEMANTIC_SCHEMA_VERSION = '6'
L2_FTS_SCHEMA_VERSION = '1'
FACTS_FTS_SCHEMA_VERSION = '1'

_JOB_QUEUE_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS job_queue (
      job_id           TEXT PRIMARY KEY,
      job_type         TEXT NOT NULL CHECK (job_type IN (
        'l1_window', 'l1_stage1b_backfill', 'l2_extract', 'l2_media_notes', 'retention_sweep', 'l3_distill',
        'speaker_claim_sweep'
      )),
      target_key       TEXT NOT NULL,
      priority         INTEGER NOT NULL DEFAULT 50,
      status           TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed', 'deferred')),
      attempts         INTEGER NOT NULL DEFAULT 0,
      not_before_ms    INTEGER NOT NULL DEFAULT 0,
      last_error       TEXT,
      payload_json     TEXT NOT NULL DEFAULT '{}',
      created_at_ms    INTEGER NOT NULL,
      updated_at_ms    INTEGER NOT NULL
    )
    """

_DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS l1_screen_spans (
      span_id          TEXT PRIMARY KEY,
      device_id        TEXT NOT NULL,
      adapter          TEXT NOT NULL,
      span_kind        TEXT NOT NULL CHECK (span_kind IN ('focused', 'alive_special')),
      start_ms         INTEGER NOT NULL,
      end_ms           INTEGER NOT NULL,
      app_name         TEXT NOT NULL,
      window_title     TEXT NOT NULL,
      domain           TEXT,
      category         TEXT NOT NULL,
      platform         TEXT,
      redacted         INTEGER NOT NULL DEFAULT 0
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_scr_time ON l1_screen_spans(device_id, start_ms, end_ms)',
    """
    CREATE TABLE IF NOT EXISTS speaker_registry (
      speaker_ref        TEXT PRIMARY KEY,
      display_name       TEXT NOT NULL,
      name_source        TEXT NOT NULL CHECK (name_source IN ('claimed', 'context_inferred', 'diarization_label')),
      is_self            INTEGER NOT NULL DEFAULT 0,
      calibration_state  TEXT NOT NULL DEFAULT 'uncalibrated',
      updated_at_ms      INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS speaker_aliases (
      raw_speaker_key    TEXT PRIMARY KEY,
      speaker_ref        TEXT NOT NULL REFERENCES speaker_registry(speaker_ref) ON DELETE CASCADE,
      bound_at_ms        INTEGER NOT NULL,
      bound_by           TEXT NOT NULL DEFAULT 'auto'
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_alias_ref ON speaker_aliases(speaker_ref)',
    """
    CREATE TABLE IF NOT EXISTS l1_scenes (
      scene_id              TEXT PRIMARY KEY,
      primary_date          TEXT NOT NULL,
      start_ms              INTEGER NOT NULL,
      end_ms                INTEGER NOT NULL,
      speech_ms             INTEGER NOT NULL DEFAULT 0,
      spans_midnight        INTEGER NOT NULL DEFAULT 0,
      lifecycle             TEXT NOT NULL CHECK (lifecycle IN (
        'open', 'cooling', 'sealed', 'edited', 'recomputing', 'tombstoned'
      )),
      tx_state              TEXT NOT NULL CHECK (tx_state IN ('complete', 'partial', 'pending', 'notext')),
      scene_type            TEXT NOT NULL CHECK (scene_type IN (
        'meeting', 'call', 'in_person_chat', 'solo_memo', 'media_consumption', 'ambient_noise', 'mixed_uncertain'
      )),
      scene_type_confidence REAL NOT NULL,
      media_subtype         TEXT CHECK (media_subtype IS NULL OR media_subtype IN (
        'educational', 'editorial', 'entertainment', 'unknown_media'
      )),
      media_ingest_path     TEXT CHECK (media_ingest_path IS NULL OR media_ingest_path IN (
        'sys_only', 'sys_with_mic_echo', 'mic_with_win_ctx', 'mic_ambient_inferred'
      )),
      has_user_commentary   INTEGER NOT NULL DEFAULT 0,
      primary_device_id     TEXT NOT NULL,
      tracks_json           TEXT NOT NULL,
      sub_windows_json      TEXT NOT NULL,
      meta_json             TEXT NOT NULL DEFAULT '{}',
      governance_json       TEXT NOT NULL,
      l1_cache_key          TEXT NOT NULL,
      l1_content_hash       TEXT NOT NULL,
      l1_rule_ver           TEXT NOT NULL,
      l1_degraded_no_llm    INTEGER NOT NULL DEFAULT 0,
      split_from_scene_id   TEXT,
      updated_at_ms         INTEGER NOT NULL
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_scenes_date ON l1_scenes(primary_date, start_ms)',
    'CREATE INDEX IF NOT EXISTS idx_scenes_range ON l1_scenes(start_ms, end_ms)',
    'CREATE INDEX IF NOT EXISTS idx_scenes_lifecycle ON l1_scenes(lifecycle, updated_at_ms)',
    """
    CREATE TABLE IF NOT EXISTS l1_scene_utterances (
      scene_id              TEXT NOT NULL REFERENCES l1_scenes(scene_id) ON DELETE CASCADE,
      local_idx             INTEGER NOT NULL,
      utterance_id          TEXT NOT NULL REFERENCES l0_utterances(utterance_id) ON DELETE CASCADE,
      track_role            TEXT NOT NULL DEFAULT 'primary' CHECK (track_role IN (
        'primary', 'secondary', 'media', 'user_commentary', 'probable_echo'
      )),
      effective_speaker_ref TEXT NOT NULL,
      speaker_interpolated  INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (scene_id, local_idx),
      UNIQUE (scene_id, utterance_id)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_scn_utt_uid ON l1_scene_utterances(utterance_id)',
    """
    CREATE TABLE IF NOT EXISTS l1_scene_redirects (
      from_scene_id    TEXT PRIMARY KEY,
      to_scene_id      TEXT NOT NULL REFERENCES l1_scenes(scene_id) ON DELETE CASCADE,
      reason           TEXT NOT NULL,
      created_at_ms    INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS l2_extractions (
      scene_id            TEXT NOT NULL REFERENCES l1_scenes(scene_id) ON DELETE CASCADE,
      l2_cache_key        TEXT NOT NULL,
      extraction_mode     TEXT NOT NULL CHECK (extraction_mode IN (
        'default', 'commentary_only', 'media_notes_on_demand'
      )),
      extraction_status   TEXT NOT NULL CHECK (extraction_status IN (
        'ok', 'provisional', 'minimal_media', 'skipped_media_noise', 'commentary_only', 'media_notes_on_demand',
        'skipped_noise', 'skipped_policy', 'partial', 'failed'
      )),
      is_active           INTEGER NOT NULL DEFAULT 1,
      model_id            TEXT NOT NULL,
      prompt_ver          TEXT NOT NULL,
      policy_ver          TEXT NOT NULL,
      payload_json        TEXT NOT NULL,
      l3_exportable       INTEGER NOT NULL DEFAULT 0,
      generated_at_ms     INTEGER NOT NULL,
      PRIMARY KEY (scene_id, l2_cache_key)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_l2_active ON l2_extractions(scene_id, extraction_mode, is_active)',
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS l2_extractions_fts USING fts5(
      scene_id UNINDEXED,
      extraction_mode UNINDEXED,
      tokens,
      tokenize='unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_overrides (
      override_id      TEXT PRIMARY KEY,
      target_scene_id  TEXT,
      op_type          TEXT NOT NULL CHECK (op_type IN (
        'split_scene', 'merge_scenes', 'override_type', 'override_governance', 'review_l2_item', 'revert_override'
      )),
      payload_json     TEXT NOT NULL,
      origin_device    TEXT NOT NULL,
      created_at_ms    INTEGER NOT NULL,
      applied_at_ms    INTEGER,
      reverted_by      TEXT
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_ovr_scene ON user_overrides(target_scene_id, created_at_ms)',
    _JOB_QUEUE_CREATE_SQL,
    'CREATE INDEX IF NOT EXISTS idx_jobs_poll ON job_queue(status, priority, not_before_ms)',
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active_dedup ON job_queue(job_type, target_key) "
    "WHERE status IN ('queued', 'running', 'deferred')",
    """
    CREATE TABLE IF NOT EXISTS memory_facts (
      fact_id         TEXT PRIMARY KEY,
      fact_key        TEXT NOT NULL,
      fact_type       TEXT NOT NULL CHECK (fact_type IN (
        'decision', 'commitment', 'action_item', 'entity_fact', 'preference', 'open_question', 'commentary_insight'
      )),
      subject_ref     TEXT NOT NULL,
      predicate       TEXT NOT NULL,
      object_value    TEXT NOT NULL,
      valid_from_ms   INTEGER NOT NULL,
      valid_to_ms     INTEGER,
      recorded_at_ms  INTEGER NOT NULL,
      superseded_by   TEXT REFERENCES memory_facts(fact_id),
      status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded','retracted','resolved')),
      confidence      REAL NOT NULL DEFAULT 0.75,
      privacy_scope   TEXT NOT NULL DEFAULT 'personal_local' CHECK (privacy_scope IN (
        'personal_local', 'shareable_derivative'
      )),
      source_scene_id TEXT REFERENCES l1_scenes(scene_id) ON DELETE SET NULL,
      source_item_id  TEXT,
      evidence_json   TEXT NOT NULL DEFAULT '[]',
      meta_json       TEXT NOT NULL DEFAULT '{}',
      updated_at_ms   INTEGER NOT NULL
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_facts_key_active ON memory_facts(fact_key, status, valid_from_ms DESC)',
    'CREATE INDEX IF NOT EXISTS idx_facts_subject ON memory_facts(subject_ref, status, valid_from_ms DESC)',
    'CREATE INDEX IF NOT EXISTS idx_facts_scene ON memory_facts(source_scene_id, fact_type)',
    'CREATE INDEX IF NOT EXISTS idx_facts_valid ON memory_facts(valid_from_ms, valid_to_ms)',
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memory_facts_fts USING fts5(
      fact_id UNINDEXED,
      fact_type UNINDEXED,
      tokens,
      tokenize='unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_edges (
      edge_id         TEXT PRIMARY KEY,
      src_ref         TEXT NOT NULL,
      edge_type       TEXT NOT NULL CHECK (edge_type IN (
        'supersedes', 'contradicts', 'supports', 'owns', 'owes_to', 'decided_on', 'participated_in', 'mentions',
        'works_on', 'related_to', 'prefers'
      )),
      dst_ref         TEXT NOT NULL,
      weight          REAL NOT NULL DEFAULT 1.0,
      valid_from_ms   INTEGER NOT NULL,
      valid_to_ms     INTEGER,
      source_scene_id TEXT REFERENCES l1_scenes(scene_id) ON DELETE SET NULL,
      evidence_json   TEXT NOT NULL DEFAULT '[]',
      updated_at_ms   INTEGER NOT NULL,
      UNIQUE (src_ref, edge_type, dst_ref, valid_from_ms)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_edges_src ON memory_edges(src_ref, edge_type, valid_from_ms DESC)',
    'CREATE INDEX IF NOT EXISTS idx_edges_dst ON memory_edges(dst_ref, edge_type, valid_from_ms DESC)',
    """
    CREATE TABLE IF NOT EXISTS speaker_claim_candidates (
      candidate_id      TEXT PRIMARY KEY,
      raw_speaker_key   TEXT NOT NULL,
      speaker_ref       TEXT NOT NULL,
      suggested_name    TEXT NOT NULL,
      suggested_ref     TEXT,
      evidence_kind     TEXT NOT NULL CHECK (evidence_kind IN (
        'self_bootstrap', 'meeting_title_1on1', 'im_chat_cooccur', 'self_intro_utterance', 'l2_participant_hint',
        'multi_signal'
      )),
      confidence        REAL NOT NULL,
      supporting_scenes INTEGER NOT NULL DEFAULT 1,
      evidence_json     TEXT NOT NULL DEFAULT '[]',
      status            TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'auto_applied', 'approved', 'rejected'
      )),
      created_at_ms     INTEGER NOT NULL,
      updated_at_ms     INTEGER NOT NULL,
      UNIQUE (raw_speaker_key, suggested_name)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_spk_claim_status ON speaker_claim_candidates(status, confidence DESC)',
    """
    CREATE TABLE IF NOT EXISTS person_directory (
      person_id        TEXT PRIMARY KEY,
      real_name        TEXT NOT NULL,
      name_key         TEXT NOT NULL,
      pinyin           TEXT,
      nicknames_json   TEXT NOT NULL DEFAULT '[]',
      variants_json    TEXT NOT NULL DEFAULT '[]',
      org_path         TEXT NOT NULL DEFAULT '',
      dept             TEXT NOT NULL DEFAULT '',
      job_title        TEXT NOT NULL DEFAULT '',
      ambiguous        INTEGER NOT NULL DEFAULT 0,
      speaker_ref      TEXT,
      link_source      TEXT NOT NULL DEFAULT 'none' CHECK (link_source IN ('none','auto','user')),
      status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','departed')),
      departed_since_ms INTEGER,
      mention_count    INTEGER NOT NULL DEFAULT 0,
      card_count       INTEGER NOT NULL DEFAULT 0,
      first_seen_ms    INTEGER,
      last_seen_ms     INTEGER,
      updated_at_ms    INTEGER NOT NULL
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_person_dir_name ON person_directory(name_key)',
    """
    CREATE TABLE IF NOT EXISTS person_mentions (
      span_id          TEXT NOT NULL,
      kind             TEXT NOT NULL CHECK (kind IN ('card','nickname','chat_title','reverse')),
      real_raw         TEXT NOT NULL,
      nick_raw         TEXT NOT NULL DEFAULT '',
      org_raw          TEXT NOT NULL DEFAULT '',
      title_raw        TEXT NOT NULL DEFAULT '',
      anchored         INTEGER NOT NULL DEFAULT 1,
      start_ms         INTEGER NOT NULL,
      person_id        TEXT,
      topics_json      TEXT NOT NULL DEFAULT '[]',
      updated_at_ms    INTEGER NOT NULL,
      PRIMARY KEY (span_id, kind, real_raw, nick_raw, org_raw)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_person_mentions_person ON person_mentions(person_id, start_ms)',
    'CREATE INDEX IF NOT EXISTS idx_person_mentions_raw ON person_mentions(kind, real_raw, nick_raw)',
    """
    CREATE TABLE IF NOT EXISTS person_overrides (
      kind             TEXT NOT NULL CHECK (kind IN ('spelling','nickname_owner','link','status')),
      subject          TEXT NOT NULL,
      value            TEXT NOT NULL,
      created_at_ms    INTEGER NOT NULL,
      PRIMARY KEY (kind, subject)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS l3_distill_runs (
      scene_id          TEXT NOT NULL,
      l2_cache_key      TEXT NOT NULL,
      distill_ver       TEXT NOT NULL,
      facts_created     INTEGER NOT NULL DEFAULT 0,
      facts_superseded  INTEGER NOT NULL DEFAULT 0,
      edges_created     INTEGER NOT NULL DEFAULT 0,
      distilled_at_ms   INTEGER NOT NULL,
      l2_payload_hash   TEXT,
      PRIMARY KEY (scene_id, l2_cache_key, distill_ver)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS twin_persona_profile (
      profile_key       TEXT PRIMARY KEY,
      display_name      TEXT NOT NULL DEFAULT 'self',
      speaking_style    TEXT NOT NULL DEFAULT '',
      decision_prefs    TEXT NOT NULL DEFAULT '[]',
      active_topics     TEXT NOT NULL DEFAULT '[]',
      vocab_aliases     TEXT NOT NULL DEFAULT '[]',
      source_fact_count INTEGER NOT NULL DEFAULT 0,
      updated_at_ms     INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS twin_action_audit (
      action_id         TEXT PRIMARY KEY,
      tier              TEXT NOT NULL CHECK (tier IN (
        'T0_READ', 'T1_DRAFT_LOCAL', 'T2_LOCAL_MUTATE', 'T3_EXTERNAL_EXEC'
      )),
      action_type       TEXT NOT NULL,
      payload_json      TEXT NOT NULL DEFAULT '{}',
      target_scope      TEXT NOT NULL DEFAULT '',
      status            TEXT NOT NULL CHECK (status IN (
        'blocked', 'pending_approval', 'approved', 'rejected', 'executed'
      )),
      reason            TEXT NOT NULL DEFAULT '',
      evidence_json     TEXT NOT NULL DEFAULT '[]',
      requested_by      TEXT NOT NULL DEFAULT 'twin',
      created_at_ms     INTEGER NOT NULL,
      decided_at_ms     INTEGER,
      executed_at_ms    INTEGER,
      result_json       TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_twin_audit_status ON twin_action_audit(status, created_at_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS tombstones (
      entity_type      TEXT NOT NULL CHECK (entity_type IN ('scene', 'utterance', 'day_audio')),
      entity_id        TEXT NOT NULL,
      primary_date     TEXT NOT NULL,
      reason           TEXT NOT NULL,
      purged_at_ms     INTEGER NOT NULL,
      PRIMARY KEY (entity_type, entity_id)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_tomb_date ON tombstones(primary_date, purged_at_ms)',
    """
    CREATE TABLE IF NOT EXISTS vocab_candidates (
      candidate_id       TEXT PRIMARY KEY,
      canonical_term     TEXT NOT NULL,
      kind               TEXT NOT NULL CHECK (kind IN ('person', 'project', 'org', 'term')),
      rule_mode          TEXT NOT NULL DEFAULT 'bias_only' CHECK (rule_mode IN ('bias_only', 'replace_rule')),
      surface_variant    TEXT NOT NULL DEFAULT '',
      status             TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN (
        'candidate', 'pending_review', 'approved', 'rejected', 'pinned', 'archived'
      )),
      scene_count        INTEGER NOT NULL DEFAULT 1,
      occurrence_count   INTEGER NOT NULL DEFAULT 1,
      scene_ids_json     TEXT NOT NULL DEFAULT '[]',
      score              REAL NOT NULL DEFAULT 0.0,
      first_seen_ms      INTEGER NOT NULL,
      last_seen_ms       INTEGER NOT NULL,
      sync_state         TEXT NOT NULL DEFAULT 'local_only' CHECK (sync_state IN (
        'local_only', 'pending_restart', 'synced'
      )),
      updated_at_ms      INTEGER NOT NULL,
      UNIQUE (canonical_term, rule_mode, surface_variant)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_vocab_status ON vocab_candidates(status, score DESC)',
    """
    CREATE TABLE IF NOT EXISTS recompute_runs (
      run_id            TEXT PRIMARY KEY,
      profile_name      TEXT NOT NULL,
      profile_json      TEXT NOT NULL DEFAULT '{}',
      layers_json       TEXT NOT NULL DEFAULT '[]',
      scope_json        TEXT NOT NULL DEFAULT '{}',
      status            TEXT NOT NULL CHECK (status IN (
        'planned', 'running', 'completed', 'partial', 'failed', 'rolled_back'
      )),
      snapshot_json     TEXT NOT NULL DEFAULT '{}',
      stats_json        TEXT NOT NULL DEFAULT '{}',
      started_at_ms     INTEGER NOT NULL,
      finished_at_ms    INTEGER,
      rolled_back_at_ms INTEGER
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_recompute_runs_status ON recompute_runs(status, started_at_ms DESC)',
    """
    CREATE TABLE IF NOT EXISTS semantic_embeddings (
      entity_type   TEXT NOT NULL CHECK (entity_type IN ('memory_fact', 'l2_scene', 'l0_utterance')),
      entity_id     TEXT NOT NULL,
      scene_id      TEXT,
      model_id      TEXT NOT NULL,
      dim           INTEGER NOT NULL,
      content_hash  TEXT NOT NULL,
      vec_blob      BLOB NOT NULL,
      updated_at_ms INTEGER NOT NULL,
      PRIMARY KEY (entity_type, entity_id, model_id)
    )
    """,
    # Holds all that readers ask to learn whether their cached vectors are still current
    'CREATE INDEX IF NOT EXISTS idx_sem_emb_state ON semantic_embeddings(entity_type, model_id, updated_at_ms, dim)',
    'CREATE INDEX IF NOT EXISTS idx_sem_emb_scene ON semantic_embeddings(scene_id)',
    """
    CREATE TABLE IF NOT EXISTS proactive_dispatches (
      dispatch_id     TEXT PRIMARY KEY,
      dedup_key       TEXT NOT NULL UNIQUE,
      trigger_kind    TEXT NOT NULL CHECK (trigger_kind IN (
        'morning_radar', 'evening_report', 'pre_meeting_brief', 'custom'
      )),
      title           TEXT NOT NULL,
      summary_text    TEXT NOT NULL,
      markdown        TEXT NOT NULL,
      target_label    TEXT NOT NULL DEFAULT '',
      channel_results TEXT NOT NULL DEFAULT '{}',
      status          TEXT NOT NULL DEFAULT 'created' CHECK (status IN (
        'created', 'delivered', 'partial', 'failed', 'dismissed'
      )),
      privacy_safe    INTEGER NOT NULL DEFAULT 1,
      created_at_ms   INTEGER NOT NULL,
      delivered_at_ms INTEGER
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_proactive_created ON proactive_dispatches(created_at_ms DESC)',
    'CREATE INDEX IF NOT EXISTS idx_proactive_kind_ts ON proactive_dispatches(trigger_kind, created_at_ms DESC)',
    """
    CREATE VIEW IF NOT EXISTS v_l3_eligible_scenes AS
    SELECT
      s.scene_id,
      s.primary_date,
      s.start_ms,
      s.end_ms,
      s.scene_type,
      s.primary_device_id,
      l.l2_cache_key,
      l.extraction_mode,
      l.extraction_status,
      l.model_id,
      l.prompt_ver,
      l.policy_ver,
      l.payload_json,
      l.generated_at_ms
    FROM l1_scenes s
    JOIN l2_extractions l ON l.scene_id = s.scene_id
    WHERE s.lifecycle IN ('sealed', 'edited')
      AND l.is_active = 1
      AND l.extraction_status IN ('ok', 'commentary_only')
      AND l.l3_exportable = 1
    """,
)


def _l2_fts_tokens(payload_json: str) -> str:
    """Build CJK-bigram + ASCII tokens from an L2 payload JSON string."""
    try:
        data = json.loads(payload_json or '{}')
    except ValueError:
        return ''
    if not isinstance(data, dict):
        return ''
    parts: list[str] = []
    if data.get('title'):
        parts.append(str(data['title']))
    for t in data.get('topics') or []:
        parts.append(str(t))
    for b in data.get('summary_bullets') or []:
        if isinstance(b, dict) and b.get('text'):
            parts.append(str(b['text']))
    for d in data.get('decisions') or []:
        if isinstance(d, dict):
            if d.get('statement'):
                parts.append(str(d['statement']))
            if d.get('rationale'):
                parts.append(str(d['rationale']))
    for c in data.get('commitments') or []:
        if isinstance(c, dict) and c.get('what'):
            parts.append(str(c['what']))
    for a in data.get('action_items') or []:
        if isinstance(a, dict) and a.get('title'):
            parts.append(str(a['title']))
    for q in data.get('open_questions') or []:
        if isinstance(q, dict) and q.get('question'):
            parts.append(str(q['question']))
    for cn in data.get('commentary_notes') or []:
        if isinstance(cn, dict) and cn.get('text'):
            parts.append(str(cn['text']))
    mn = data.get('media_notes')
    if isinstance(mn, dict):
        for tk in mn.get('takeaways') or []:
            if isinstance(tk, dict) and tk.get('text'):
                parts.append(str(tk['text']))
        for cp in mn.get('concepts') or []:
            if isinstance(cp, dict):
                if cp.get('term'):
                    parts.append(str(cp['term']))
                if cp.get('brief'):
                    parts.append(str(cp['brief']))
    for ent in data.get('entities') or []:
        if isinstance(ent, dict):
            if ent.get('canonical_name'):
                parts.append(str(ent['canonical_name']))
            for sf in ent.get('surface_forms') or []:
                parts.append(str(sf))
    return rfts.tokenize_for_fts('\n'.join(p for p in parts if p))


def upsert_l2_fts(
    con: sqlite3.Connection,
    scene_id: str,
    l2_cache_key: str,
    extraction_mode: str,
    payload_json: str,
    *,
    is_active: bool = True,
) -> None:
    """Insert or replace one active l2_extractions row in l2_extractions_fts (keyed by rowid)."""
    if not rfts.has_table(con, 'l2_extractions_fts'):
        return
    src = con.execute(
        'SELECT rowid FROM l2_extractions WHERE scene_id = ? AND l2_cache_key = ?',
        (scene_id, l2_cache_key),
    ).fetchone()
    if src is None:
        return
    rid = int(src[0])
    con.execute('DELETE FROM l2_extractions_fts WHERE rowid = ?', (rid,))
    if not is_active:
        return
    tokens = _l2_fts_tokens(payload_json)
    if tokens:
        con.execute(
            'INSERT INTO l2_extractions_fts (rowid, scene_id, extraction_mode, tokens) VALUES (?, ?, ?, ?)',
            (rid, scene_id, extraction_mode, tokens),
        )


def delete_l2_fts_for_scene(con: sqlite3.Connection, scene_id: str, extraction_mode: str | None = None) -> None:
    """Remove FTS entries for a scene (optionally scoped by extraction_mode) via source rowid."""
    if not rfts.has_table(con, 'l2_extractions_fts'):
        return
    if extraction_mode is None:
        con.execute(
            'DELETE FROM l2_extractions_fts WHERE rowid IN (SELECT rowid FROM l2_extractions WHERE scene_id = ?)',
            (scene_id,),
        )
    else:
        con.execute(
            'DELETE FROM l2_extractions_fts WHERE rowid IN '
            '(SELECT rowid FROM l2_extractions WHERE scene_id = ? AND extraction_mode = ?)',
            (scene_id, extraction_mode),
        )


def rebuild_l2_fts(con: sqlite3.Connection, *, batch_size: int = 500) -> dict:
    """Rebuild l2_extractions_fts keyed by l2_extractions.rowid.

    Holds what incremental writes keep: active rows of scenes that are not tombstoned (tombstoning drops theirs).
    """
    t0 = int(time.time() * 1000)
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    indexed = 0
    try:
        if rfts.has_table(con, 'l2_extractions_fts'):
            con.execute('DELETE FROM l2_extractions_fts')
            cur = con.execute(
                'SELECT rowid, scene_id, extraction_mode, payload_json '
                'FROM l2_extractions WHERE is_active = 1 '
                "AND scene_id NOT IN (SELECT scene_id FROM l1_scenes WHERE lifecycle = 'tombstoned')"
            )
            while True:
                chunk = cur.fetchmany(batch_size)
                if not chunk:
                    break
                rows = []
                for rid, sid, mode, pj in chunk:
                    toks = _l2_fts_tokens(pj)
                    if toks:
                        rows.append((rid, sid, mode, toks))
                if rows:
                    con.executemany(
                        'INSERT INTO l2_extractions_fts (rowid, scene_id, extraction_mode, tokens) VALUES (?, ?, ?, ?)',
                        rows,
                    )
                    indexed += len(rows)
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    return {'ok': True, 'l2_indexed': indexed, 'took_ms': int(time.time() * 1000) - t0}


# The text a memory fact is searched by. It includes the subject's name: `spk:person:…` says nothing to a person.
FACT_TEXT_SQL = (
    "lower(mf.subject_ref || ' ' || COALESCE((SELECT sr.display_name FROM speaker_registry sr "
    "WHERE sr.speaker_ref = mf.subject_ref), '') || ' ' || mf.predicate || ' ' || mf.object_value)"
)


def _fact_fts_tokens(subject_ref: str, subject_name: str | None, predicate: str, object_value: str) -> str:
    return rfts.tokenize_for_fts('\n'.join(p for p in (subject_ref, subject_name, predicate, object_value) if p))


def upsert_fact_fts(
    con: sqlite3.Connection,
    fact_id: str,
    fact_type: str,
    subject_ref: str,
    predicate: str,
    object_value: str,
    *,
    status: str = 'active',
) -> None:
    """Insert or replace one memory_facts row in memory_facts_fts (keyed by rowid)."""
    if not rfts.has_table(con, 'memory_facts_fts'):
        return
    src = con.execute(
        'SELECT rowid, (SELECT display_name FROM speaker_registry WHERE speaker_ref = ?) '
        'FROM memory_facts WHERE fact_id = ?',
        (subject_ref, fact_id),
    ).fetchone()
    if src is None:
        return
    rid = int(src[0])
    con.execute('DELETE FROM memory_facts_fts WHERE rowid = ?', (rid,))
    if status == 'retracted':
        return
    toks = _fact_fts_tokens(subject_ref, src[1], predicate, object_value)
    if toks:
        con.execute(
            'INSERT INTO memory_facts_fts (rowid, fact_id, fact_type, tokens) VALUES (?, ?, ?, ?)',
            (rid, fact_id, fact_type, toks),
        )


def reindex_speaker_facts(con: sqlite3.Connection, speaker_ref: str) -> None:
    """Index the facts about one speaker again; call after their display name changed."""
    if not rfts.has_table(con, 'memory_facts'):
        return
    for r in con.execute(
        'SELECT fact_id, fact_type, subject_ref, predicate, object_value, status FROM memory_facts '
        'WHERE subject_ref = ?',
        (speaker_ref,),
    ).fetchall():
        upsert_fact_fts(con, r[0], r[1], r[2], r[3], r[4], status=r[5])


def rebuild_facts_fts(con: sqlite3.Connection, *, batch_size: int = 500) -> dict:
    """Rebuild memory_facts_fts keyed by memory_facts.rowid."""
    t0 = int(time.time() * 1000)
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    indexed = 0
    try:
        if rfts.has_table(con, 'memory_facts_fts'):
            con.execute('DELETE FROM memory_facts_fts')
            cur = con.execute(
                'SELECT mf.rowid, fact_id, fact_type, subject_ref, display_name, predicate, object_value '
                'FROM memory_facts mf LEFT JOIN speaker_registry sr ON sr.speaker_ref = mf.subject_ref '
                "WHERE status != 'retracted'"
            )
            while True:
                chunk = cur.fetchmany(batch_size)
                if not chunk:
                    break
                rows = []
                for rid, fid, ftype, *text in chunk:
                    toks = _fact_fts_tokens(*text)
                    if toks:
                        rows.append((rid, fid, ftype, toks))
                if rows:
                    con.executemany(
                        'INSERT INTO memory_facts_fts (rowid, fact_id, fact_type, tokens) VALUES (?, ?, ?, ?)',
                        rows,
                    )
                    indexed += len(rows)
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    return {'ok': True, 'facts_indexed': indexed, 'took_ms': int(time.time() * 1000) - t0}


def l2_fts_is_ready(con: sqlite3.Connection) -> bool:
    """Return True if l2_extractions_fts exists and contains at least one row."""
    if not rfts.has_table(con, 'l2_extractions_fts'):
        return False
    return con.execute('SELECT 1 FROM l2_extractions_fts LIMIT 1').fetchone() is not None


def _migrate_job_queue_v2(con: sqlite3.Connection) -> None:
    """Upgrade job_queue CHECK constraint to allow l3_distill and speaker_claim_sweep cleanly."""
    if not rfts.has_table(con, 'job_queue'):
        return
    cols = {r[1] for r in con.execute('PRAGMA table_info(job_queue)')}
    if 'payload_json' not in cols:
        con.execute("ALTER TABLE job_queue ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}'")
    sql_row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='job_queue'").fetchone()
    ddl = (sql_row[0] or '') if sql_row else ''
    if "'l3_distill'" in ddl:
        return
    con.execute('ALTER TABLE job_queue RENAME TO _job_queue_v1')
    con.execute(_JOB_QUEUE_CREATE_SQL)
    con.execute('CREATE INDEX IF NOT EXISTS idx_jobs_poll ON job_queue(status, priority, not_before_ms)')
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active_dedup ON job_queue(job_type, target_key) "
        "WHERE status IN ('queued', 'running', 'deferred')"
    )
    con.execute(
        'INSERT INTO job_queue (job_id, job_type, target_key, priority, status, attempts, not_before_ms, last_error, '
        'payload_json, created_at_ms, updated_at_ms) '
        "SELECT job_id, job_type, target_key, priority, status, attempts, not_before_ms, last_error, "
        "COALESCE(payload_json, '{}'), created_at_ms, updated_at_ms FROM _job_queue_v1"
    )
    con.execute('DROP TABLE _job_queue_v1')


def ensure_semantic_schema(con: sqlite3.Connection) -> None:
    """Create all Phase 1 & Phase 2 semantic tables, indexes, FTS5 tables, and L3 view idempotently.

    Does NOT start or commit transactions on the caller's behalf.
    """
    if rfts.has_table(con, 'l0_utterances'):
        con.execute('CREATE INDEX IF NOT EXISTS idx_l0_speaker ON l0_utterances(speaker_ref, start_ms)')
    for stmt in _DDL_STATEMENTS:
        con.execute(stmt)

    con.execute('DROP INDEX IF EXISTS idx_sem_emb_type_model')  # a prefix of idx_sem_emb_state
    _migrate_job_queue_v2(con)
    if 'l2_payload_hash' not in {r[1] for r in con.execute('PRAGMA table_info(l3_distill_runs)')}:
        con.execute('ALTER TABLE l3_distill_runs ADD COLUMN l2_payload_hash TEXT')

    if rfts.has_table(con, 'settings'):
        for key, version in (
            ('semantic_schema_version', SEMANTIC_SCHEMA_VERSION),
            ('l2_fts_schema_version', L2_FTS_SCHEMA_VERSION),
            ('facts_fts_schema_version', FACTS_FTS_SCHEMA_VERSION),
        ):
            row = con.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
            if row is None or row[0] != version:
                con.execute(
                    'INSERT INTO settings (key, value) VALUES (?, ?) '
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    (key, version),
                )
