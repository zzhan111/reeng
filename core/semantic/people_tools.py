"""people_tools.py — who is this person / whose voice is this, and agent-proposed speaker claims (MCP backends).

- person_lookup(name): directory entries for a name, nickname or homophone, with linked voices, mention counts
  per day and topic words. Never the screen text the mentions came from.
- speaker_context(ref): a voice's registry entry, short samples across scenes, its claims with itemized scores,
  and on request the presence check for named people ("could this be 贾宝玉?"), without writing anything.
- propose_speaker_claim(ref, name, reason): files a pending claim for review. Approval still goes through
  resolve_speaker_claim. Only CAM++ voices (wincl:*, mobile:*); screen-source buckets (win:*, sp:*) mix many
  people and must never be bound to one person wholesale.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from typing import Any

from . import claim_scoring as cs
from . import people_sync as people
from .claim_scoring import rfts
from .ulid import new_ulid

PROPOSABLE_RAW_RE = re.compile(r'^(wincl:\d{1,6}|mobile:[a-z0-9_.-]{1,40}:\d{1,6})$')
SPEAKER_REF_RE = re.compile(r'^spk:[a-zA-Z0-9_.:-]{1,80}$')
MAX_PENDING_PROPOSALS = 30
REASON_MIN, REASON_MAX = 8, 300
MAX_NAME_CHARS = 20


def _now_ms() -> int:
    return int(time.time() * 1000)


def _in_ranges(ms: int, ranges: list[tuple[int, int]]) -> bool:
    return any(a <= ms <= b for a, b in ranges)


def _clean_name(name: Any) -> str:
    s = str(name or '').strip()
    if not s or len(s) > MAX_NAME_CHARS or any(ord(ch) < 32 for ch in s):
        raise ValueError(f'name must be 1..{MAX_NAME_CHARS} characters')
    return s


def _check_ref(ref: Any) -> str:
    s = str(ref or '').strip()
    if not SPEAKER_REF_RE.match(s):
        raise ValueError(f'invalid speaker_ref: {ref!r}')
    return s


def _registry(con: sqlite3.Connection, ref: str) -> dict[str, Any] | None:
    if not rfts.has_table(con, 'speaker_registry'):
        return None
    r = con.execute(
        'SELECT speaker_ref, display_name, name_source, is_self FROM speaker_registry WHERE speaker_ref = ?', (ref,)
    ).fetchone()
    return dict(zip(('speaker_ref', 'display_name', 'name_source', 'is_self'), r, strict=True)) if r else None


def _alias_target(con: sqlite3.Connection, ref: str) -> str | None:
    """The ref a raw voice key is bound to (spk:mobile:iphone:2 -> spk:win:889), if any."""
    if not ref.startswith('spk:') or not rfts.has_table(con, 'speaker_aliases'):
        return None
    r = con.execute('SELECT speaker_ref FROM speaker_aliases WHERE raw_speaker_key = ?', (ref[4:],)).fetchone()
    return str(r[0]) if r and str(r[0]) != ref else None


def _is_self_ref(con: sqlite3.Connection, ref: str | None) -> bool:
    if not ref:
        return False
    if ref == 'spk:self':
        return True
    reg = _registry(con, ref)
    return bool(reg and reg['is_self'])


def _claims_for(
    con: sqlite3.Connection,
    where: str,
    params: tuple,
    limit: int = 20,
    *,
    cloud: bool = False,
    blocked: frozenset[str] | set[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Claims matching `where`. cloud: claims involving the user are left out (as reeng_speaker_claims does),
    scores lose privacy-locked scene ids, proposals lose locked scenes."""
    if not rfts.has_table(con, 'speaker_claim_candidates'):
        return []
    out = []
    for r in con.execute(
        'SELECT candidate_id, speaker_ref, suggested_name, suggested_ref, status, evidence_json '
        f'FROM speaker_claim_candidates WHERE {where} ORDER BY updated_at_ms DESC LIMIT ?', (*params, limit)
    ):
        try:
            ev = json.loads(r[5] or '[]')
        except ValueError:
            ev = []
        score = next((e for e in ev if isinstance(e, dict) and e.get('kind') == 'score'), None)
        if cloud:
            if _is_self_ref(con, r[1]) or _is_self_ref(con, r[3]) or _is_self_ref(con, _alias_target(con, r[1])):
                continue
            score = cs.redact_score(score, blocked)
        out.append({
            'candidate_id': r[0], 'speaker_ref': r[1], 'suggested_name': r[2], 'suggested_ref': r[3],
            'status': r[4],
            'score': None if score is None else {k: score.get(k) for k in ('verdict', 'total', 'items', 'presence')},
            'proposals': [
                {'reason': e.get('reason'), 'proposed_by': e.get('proposed_by'),
                 'scene_ids': [x for x in e.get('scene_ids', []) if x not in blocked]}
                for e in ev if isinstance(e, dict) and e.get('kind') == 'agent_proposal'
            ],
        })
    return out


# ------------------------------------------------------------------------------------------ lookup

def _candidates(directory: cs.Directory, name: str) -> list[tuple[dict[str, Any], str]]:
    """Every person a name could mean, with how it matched (not only unique matches)."""
    key = people.name_key(name)
    py = people.name_pinyin(name) or ''
    seen: dict[str, str] = {}
    for how, index, k in (('name', directory.by_key, key), ('nickname', directory.by_nick, key),
                          ('pinyin', directory.by_pinyin, py)):
        for pid in sorted(index.get(k, ())) if k else ():
            seen.setdefault(pid, how)
    return [(directory.people[pid], how) for pid, how in seen.items()]


def person_lookup(
    con: sqlite3.Connection,
    name: str,
    *,
    recent_days: int = 30,
    now_ms: int | None = None,
    exclude_ranges: list[tuple[int, int]] | None = None,
    exclude_scene_ids: frozenset[str] | set[str] | None = None,
    cloud: bool = False,
    max_people: int = 5,
) -> dict[str, Any]:
    """Directory entries for `name`. Every count and date is computed from mentions outside exclude_ranges
    (the cloud profile passes the privacy-locked periods)."""
    name = _clean_name(name)
    directory = cs.load_directory(con)
    if directory is None:
        return {'ok': True, 'directory': False, 'query': name, 'matches': [],
                'note': 'people directory not built yet (people-sync has not run)'}
    now = int(now_ms if now_ms is not None else _now_ms())
    since = now - max(1, min(int(recent_days), 90)) * 86_400_000
    ranges = exclude_ranges or []
    cands = _candidates(directory, name)
    out = []
    for p, how in cands[:max_people]:
        pid = p['person_id']
        days: Counter[str] = Counter()
        kinds: Counter[str] = Counter()
        windows: set[int] = set()
        all_windows: set[int] = set()
        first = last = None
        for start, kind in con.execute(
            'SELECT start_ms, kind FROM person_mentions WHERE person_id = ? ORDER BY start_ms', (pid,),
        ):
            if _in_ranges(int(start), ranges):
                continue
            all_windows.add(int(start) // people.SIGHTING_WINDOW_MS)
            first = int(start) if first is None else first
            last = int(start)
            if int(start) < since:
                continue
            w = int(start) // people.SIGHTING_WINDOW_MS
            if w not in windows:  # one sighting per 10-minute window, as the directory counts them
                windows.add(w)
                days[cs._day(int(start))] += 1
                kinds[str(kind)] += 1
        ref = p.get('speaker_ref')
        voices = []
        if ref:
            reg = _registry(con, ref) or {}
            voices.append({'speaker_ref': ref, 'display_name': reg.get('display_name'), 'link': p.get('link_source')})
            if rfts.has_table(con, 'speaker_aliases'):
                voices += [{'speaker_ref': f'spk:{r[0]}', 'bound_to': ref}
                           for r in con.execute('SELECT raw_speaker_key FROM speaker_aliases WHERE speaker_ref = ? '
                                                'ORDER BY raw_speaker_key', (ref,))]
        out.append({
            'person_id': pid,
            'real_name': p['real_name'],
            'matched_by': how,
            'nicknames': json.loads(p.get('nicknames_json') or '[]'),
            'dept': p.get('dept'),
            'org_path': p.get('org_path'),
            'job_title': p.get('job_title'),
            'ambiguous': bool(p.get('ambiguous')),
            'status': p.get('status') or 'active',
            'departed_since': cs._day(p['departed_since_ms']) if p.get('departed_since_ms') else None,
            'is_self': _is_self_ref(con, ref),
            'voices': voices,
            'sightings_total': len(all_windows),
            'card_count': p.get('card_count'),
            'first_seen': cs._day(first) if first is not None else None,
            'last_seen': cs._day(last) if last is not None else None,
            'recent': {
                'days': recent_days,
                'sightings_by_day': dict(sorted(days.items())),
                'by_kind': dict(kinds),
            },
            'claims': _claims_for(con, 'suggested_name = ? OR (suggested_ref IS NOT NULL AND suggested_ref = ?)',
                                  (p['real_name'], ref or ''), cloud=cloud, blocked=exclude_scene_ids or frozenset()),
        })
    return {'ok': True, 'directory': True, 'query': name, 'count': len(cands), 'matches': out}


# ----------------------------------------------------------------------------------------- context

def _voice_rows(con: sqlite3.Connection, ref: str, limit: int = 5000) -> list[tuple[str, int, int, str, str, str]]:
    """(utterance_id, start, end, scene_id, text, track_role) for the voice, newest first."""
    return [
        (str(r[0]), int(r[1]), int(r[2]), str(r[3]), str(r[4] or ''), str(r[5] or ''))
        for r in con.execute(
            'SELECT u.utterance_id, u.start_ms, u.end_ms, su.scene_id, u.text_clean, su.track_role '
            'FROM l1_scene_utterances su JOIN l1_scenes s ON s.scene_id = su.scene_id '
            'JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
            "WHERE (su.effective_speaker_ref = ? OR u.speaker_ref = ?) AND s.lifecycle != 'tombstoned' "
            'ORDER BY u.start_ms DESC LIMIT ?',
            (ref, ref, limit),
        )
    ]


def speaker_context(
    con: sqlite3.Connection,
    speaker_ref: str,
    *,
    names: list[str] | None = None,
    samples: int = 6,
    max_chars: int = 120,
    exclude_scene_ids: frozenset[str] | set[str] | None = None,
    skip_text=None,
    cloud: bool = False,
) -> dict[str, Any]:
    """`skip_text(text) -> bool` drops sample sentences (the cloud profile passes the complaint filter)."""
    ref = _check_ref(speaker_ref)
    blocked = exclude_scene_ids or frozenset()
    alias_of = _alias_target(con, ref)
    reg = _registry(con, alias_of or ref)
    directory = cs.load_directory(con)
    pid = directory.by_ref.get(alias_of or ref) if directory else None
    person = directory.people.get(pid) if pid else None

    rows = [r for r in _voice_rows(con, ref) if r[3] not in blocked]
    scenes: dict[str, list[tuple]] = {}
    for r in rows:
        scenes.setdefault(r[3], []).append(r)
    picked: list[dict[str, Any]] = []
    k = max(1, min(int(samples), 10))
    cap = max(40, min(int(max_chars), 200))
    # one sentence per scene, newest scenes first, then a second round: the voice across meetings, not one talk
    for round_ in range(2):
        for sid, utts in scenes.items():
            if len(picked) >= k:
                break
            good = [u for u in utts if len(u[4]) >= 6 and u[5] not in ('media', 'probable_echo')
                    and not (skip_text and skip_text(u[4]))]
            good.sort(key=lambda u: -min(len(u[4]), 60))
            if len(good) > round_:
                u = good[round_]
                picked.append({'scene_id': sid, 'utterance_id': u[0], 'date': cs._day(u[1]),
                               'text': u[4][:cap] + ('…' if len(u[4]) > cap else '')})
        if len(picked) >= k:
            break

    raw = ref[4:]
    hyps = []
    if names:
        ctx = cs._Ctx(con, directory)
        for nm in [_clean_name(n) for n in names[:5]]:
            hit = directory.match(nm) if directory else None
            target = hit[0] if hit else None
            claim = {'raw_speaker_key': raw, 'speaker_ref': ref,
                     'suggested_name': target['real_name'] if target else nm,
                     'suggested_ref': target.get('speaker_ref') if target else None, 'evidence_json': '[]'}
            sc = cs.score_claim(ctx, claim)
            if cloud:
                sc = cs.redact_score(sc, blocked) or sc
            hyps.append({'name': nm, 'person_id': target['person_id'] if target else None,
                         'real_name': target['real_name'] if target else None,
                         'matched_by': hit[1] if hit else None,
                         **{key: sc.get(key) for key in ('verdict', 'total', 'items', 'presence')}})
    return {
        'ok': True,
        'speaker_ref': ref,
        'bound_to': alias_of,
        'display_name': reg.get('display_name') if reg else None,
        'name_source': reg.get('name_source') if reg else 'unregistered',
        'is_self': _is_self_ref(con, alias_of or ref),
        'person': None if person is None else {
            'person_id': person['person_id'], 'real_name': person['real_name'], 'dept': person.get('dept'),
            'status': person.get('status')},
        'utterances': len(rows),
        'scenes': len(scenes),
        'first_date': cs._day(rows[-1][1]) if rows else None,
        'last_date': cs._day(rows[0][1]) if rows else None,
        'samples': picked,
        'claims': _claims_for(con, 'speaker_ref = ? OR raw_speaker_key = ?', (ref, raw), cloud=cloud, blocked=blocked),
        'hypotheses': hyps,
        'note': 'hypotheses are scored without any name evidence: voice match and presence only' if hyps else None,
    }


# ----------------------------------------------------------------------------------------- propose

def propose_speaker_claim(
    con: sqlite3.Connection,
    speaker_ref: str,
    name: str,
    reason: str,
    *,
    scene_ids: list[str] | None = None,
    proposed_by: str = 'mcp',
    exclude_scene_ids: frozenset[str] | set[str] | None = None,
    now_ms: int | None = None,
    cloud: bool = False,
) -> dict[str, Any]:
    """File a pending claim "voice `speaker_ref` is `name`" for the user to review. Never approves anything."""
    ref = _check_ref(speaker_ref)
    raw = ref[4:]
    if not PROPOSABLE_RAW_RE.match(raw):
        raise PermissionError('only CAM++ voices (spk:wincl:N, spk:mobile:<device>:N) can be proposed; '
                              'screen-source buckets (win:*, sp:*) mix several people')
    name = _clean_name(name)
    why = str(reason or '').strip()
    if not (REASON_MIN <= len(why) <= REASON_MAX):
        raise ValueError(f'reason (the evidence) must be {REASON_MIN}..{REASON_MAX} characters')
    sids = [str(s) for s in (scene_ids or [])][:5]
    blocked = exclude_scene_ids or frozenset()
    for sid in sids:
        if sid in blocked or con.execute(
            "SELECT 1 FROM l1_scenes WHERE scene_id = ? AND lifecycle != 'tombstoned'", (sid,)
        ).fetchone() is None:
            raise KeyError(f'scene not found: {sid}')

    if _is_self_ref(con, ref) or _is_self_ref(con, _alias_target(con, ref)):
        raise PermissionError('the voice is the user; proposals never touch spk:self')
    bound = _alias_target(con, ref)
    if bound:
        reg = _registry(con, bound) or {}
        raise PermissionError(f"the voice is already bound to {bound} ({reg.get('display_name')}); "
                              'the user has to revert that first')
    if not _voice_rows(con, ref, limit=1) and con.execute(
        'SELECT 1 FROM l0_utterances WHERE speaker_ref = ? LIMIT 1', (ref,)
    ).fetchone() is None:
        raise KeyError(f'voice not found: {ref}')

    directory = cs.load_directory(con)
    hit = directory.match(name) if directory else None
    target_ref: str | None = None
    if hit:
        real = hit[0]['real_name']
        target_ref = hit[0].get('speaker_ref')
    else:
        reg_hit = con.execute(
            "SELECT speaker_ref, display_name FROM speaker_registry WHERE display_name = ? "
            "AND name_source IN ('claimed', 'context_inferred') AND is_self = 0 LIMIT 2", (name,)
        ).fetchall() if rfts.has_table(con, 'speaker_registry') else []
        if len(reg_hit) != 1:
            raise KeyError(f'{name!r} is not a known person (people directory or a named voice)')
        real, target_ref = str(reg_hit[0][1]), str(reg_hit[0][0])
    if _is_self_ref(con, target_ref):
        raise PermissionError(f'{real} is the user; proposals never touch spk:self')

    now = int(now_ms if now_ms is not None else _now_ms())
    entry = {'kind': 'agent_proposal', 'reason': why, 'scene_ids': sids, 'proposed_by': proposed_by,
             'at_ms': now, **({'heard_as': name} if name != real else {})}
    row = con.execute(
        'SELECT candidate_id, status, evidence_json FROM speaker_claim_candidates '
        'WHERE raw_speaker_key = ? AND suggested_name = ?', (raw, real)
    ).fetchone()
    started = not con.in_transaction
    if started:
        con.execute('BEGIN IMMEDIATE')
    try:
        if row is not None and row[1] == 'rejected':
            raise PermissionError(f'the user already rejected "{raw} is {real}" ({row[0]}); not proposing it again')
        if row is not None and row[1] != 'pending':
            if started:
                con.rollback()
            return {'ok': True, 'created': False, 'candidate_id': row[0], 'status': row[1],
                    'note': 'already decided; nothing changed'}
        if row is not None:
            cid = str(row[0])
            ev = [e for e in json.loads(row[2] or '[]') if isinstance(e, dict)]
            con.execute('UPDATE speaker_claim_candidates SET evidence_json = ?, updated_at_ms = ? '
                        "WHERE candidate_id = ? AND status = 'pending'",
                        (json.dumps([*ev, entry], ensure_ascii=False), now, cid))
            created = False
        else:
            n = con.execute(
                "SELECT count(*) FROM speaker_claim_candidates WHERE status = 'pending' "
                "AND evidence_json LIKE '%agent_proposal%'"
            ).fetchone()[0]
            if n >= MAX_PENDING_PROPOSALS:
                raise PermissionError(f'{n} proposals already wait for review; resolve some first')
            cid = new_ulid('spkc_', ts_ms=now)
            con.execute(
                'INSERT INTO speaker_claim_candidates (candidate_id, raw_speaker_key, speaker_ref, suggested_name, '
                'suggested_ref, evidence_kind, confidence, supporting_scenes, evidence_json, status, created_at_ms, '
                "updated_at_ms) VALUES (?, ?, ?, ?, ?, 'multi_signal', 0.5, ?, ?, 'pending', ?, ?)",
                (cid, raw, ref, real, target_ref, max(1, len(sids)), json.dumps([entry], ensure_ascii=False), now, now),
            )
            created = True
        cs.score_pending_claims(con, candidate_ids=[cid])
        if started:
            con.commit()
    except BaseException:
        if started and con.in_transaction:
            con.rollback()
        raise
    claim = _claims_for(con, 'candidate_id = ?', (cid,), cloud=cloud, blocked=blocked)[0]
    return {'ok': True, 'created': created, 'candidate_id': cid, 'speaker_ref': ref, 'suggested_name': real,
            'suggested_ref': target_ref, 'status': 'pending', 'score': claim['score'],
            'note': 'pending: the user approves or rejects it (reeng_resolve_speaker_claim)'}
