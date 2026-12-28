"""claim_scoring.py — check speaker claims against the people directory and score them item by item.

A voice match alone is one vote. A claim reaches "suggest approve" only with a second kind of evidence:
presence (was this person there?), context (1-on-1 call title, IM co-occurrence) or being addressed
by a name that exists in the directory. Nothing here approves anything: the score is written into the
claim's evidence_json for the review card, and the user still decides.

Presence of person P for a scene the claimed voice speaks in, strongest first:
  +2   P's own (already identified) voice speaks in the same scene, or a 1-on-1 chat with P is open
       during a remote call
  +1   P appears in DingTalk within ±30 minutes
  +0.5 P appears in DingTalk the same day
  For an in-room meeting (no system-audio channel, not a call) the two DingTalk tiers count half:
  chatting with someone says little about whether they are in the room.
  Unknown is 0, never negative. Vetoes (-3): P left the company before the scene (after the last
  DingTalk sighting when no date was given), or P's own voice is speaking elsewhere at the same time.
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any

import reeng_fts as rfts

from . import people_sync as people

VOICE_STRONG_SCORE, VOICE_STRONG_MARGIN, VOICE_WEAK_SCORE = 0.65, 0.15, 0.55
NEAR_MS = 30 * 60 * 1000
CHAT_TITLE_SLACK_MS = 5 * 60 * 1000
OVERLAP_MIN_MS = 1000
VETO = -3.0
SUGGEST_AT, REVIEW_AT = 4.0, 2.0
MAX_SCENES = 30
LOCAL_TZ = dt.timezone(dt.timedelta(hours=8))
CONTEXT_POINTS = {'meeting_title_1on1': 2.0, 'im_chat_cooccur': 1.0, 'l2_participant_hint': 1.0}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _day(ms: int) -> str:
    return dt.datetime.fromtimestamp(int(ms) / 1000, LOCAL_TZ).strftime('%Y-%m-%d')


# ------------------------------------------------------------------------------------------ directory

class Directory:
    """In-memory index over person_directory: names, nicknames, OCR variants, pinyin and linked voices."""

    def __init__(self, rows: list[dict[str, Any]]):
        self.people = {r['person_id']: r for r in rows}
        self.by_key: dict[str, set[str]] = defaultdict(set)
        self.by_nick: dict[str, set[str]] = defaultdict(set)
        self.by_pinyin: dict[str, set[str]] = defaultdict(set)
        self.by_ref: dict[str, str] = {}
        for r in rows:
            pid = r['person_id']
            self.by_key[r['name_key']].add(pid)
            for v in json.loads(r.get('variants_json') or '[]'):
                self.by_key[people.name_key(v)].add(pid)
            for nk in json.loads(r.get('nicknames_json') or '[]'):
                self.by_nick[people.name_key(nk)].add(pid)
            if r.get('pinyin'):
                self.by_pinyin[r['pinyin']].add(pid)
            if r.get('speaker_ref'):
                self.by_ref[r['speaker_ref']] = pid

    def __len__(self) -> int:
        return len(self.people)

    def match(self, name: str) -> tuple[dict[str, Any], str] | None:
        """(person, how) for a spoken or written name; how is name / nickname / pinyin. None if not unique."""
        key = people.name_key(name)
        for how, index, k in (('name', self.by_key, key), ('nickname', self.by_nick, key),
                              ('pinyin', self.by_pinyin, people.name_pinyin(name) or '')):
            pids = index.get(k) if k else None
            if pids and len(pids) == 1:
                return self.people[next(iter(pids))], how
            if pids:
                return None  # ambiguous: two people answer to it
        return None


def load_directory(con: sqlite3.Connection) -> Directory | None:
    """The directory, or None when people_sync has not produced one yet (callers then keep the old rules)."""
    if not rfts.has_table(con, 'person_directory'):
        return None
    cur = con.execute('SELECT * FROM person_directory')
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    return Directory(rows) if rows else None


# ------------------------------------------------------------------------------------------- presence

class _Ctx:
    """Per-run caches so scoring many claims costs one query per person, not per scene."""

    def __init__(self, con: sqlite3.Connection, directory: Directory | None):
        self.con = con
        self.dir = directory
        self._mentions: dict[str, tuple[list[int], list[str]]] = {}
        self._voices: dict[str, list[tuple[int, int, str, str]]] = {}
        self._scene: dict[str, dict[str, Any]] = {}
        self.registered: set[str] = set()
        if rfts.has_table(con, 'speaker_registry'):
            self.registered = {
                str(r[0]) for r in con.execute(
                    "SELECT display_name FROM speaker_registry WHERE name_source IN ('claimed', 'context_inferred')"
                )
            }

    def mentions(self, pid: str) -> tuple[list[int], list[str]]:
        if pid not in self._mentions:
            rows = self.con.execute(
                'SELECT start_ms, kind FROM person_mentions WHERE person_id = ? ORDER BY start_ms', (pid,)
            ).fetchall() if rfts.has_table(self.con, 'person_mentions') else []
            self._mentions[pid] = ([int(r[0]) for r in rows], [str(r[1]) for r in rows])
        return self._mentions[pid]

    def voices(self, ref: str) -> list[tuple[int, int, str, str]]:
        """(start, end, scene_id, utterance_id) of every L1 utterance already attributed to `ref`."""
        if ref not in self._voices:
            self._voices[ref] = [
                (int(r[0]), int(r[1]), str(r[2]), str(r[3]))
                for r in self.con.execute(
                    'SELECT u.start_ms, u.end_ms, su.scene_id, u.utterance_id FROM l1_scene_utterances su '
                    'JOIN l1_scenes s ON s.scene_id = su.scene_id '
                    'JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
                    "WHERE su.effective_speaker_ref = ? AND s.lifecycle != 'tombstoned' "
                    "AND su.track_role NOT IN ('media', 'probable_echo') ORDER BY u.start_ms",
                    (ref,),
                )
            ]
        return self._voices[ref]

    def scene(self, scene_id: str) -> dict[str, Any]:
        if scene_id not in self._scene:
            r = self.con.execute(
                'SELECT scene_id, start_ms, end_ms, scene_type, primary_date FROM l1_scenes WHERE scene_id = ?',
                (scene_id,),
            ).fetchone()
            d = dict(zip(('scene_id', 'start_ms', 'end_ms', 'scene_type', 'primary_date'), r, strict=True))
            has_sys = self.con.execute(
                'SELECT 1 FROM l1_scene_utterances su JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
                "WHERE su.scene_id = ? AND u.channel = 'sys' LIMIT 1", (scene_id,)
            ).fetchone() is not None
            d['onsite'] = d['scene_type'] != 'call' and not has_sys
            self._scene[scene_id] = d
        return self._scene[scene_id]


def _claim_utterances(con: sqlite3.Connection, speaker_ref: str) -> list[tuple[str, int, int, str]]:
    """(utterance_id, start, end, scene_id) of the claimed voice, newest scenes first.

    CAM++ voices (wincl, mobile) carry their ref in L0; a screen-source bucket (win:N) only gets it in L1.
    """
    rows = con.execute(
        'SELECT u.utterance_id, u.start_ms, u.end_ms, su.scene_id FROM l0_utterances u '
        'JOIN l1_scene_utterances su ON su.utterance_id = u.utterance_id '
        'JOIN l1_scenes s ON s.scene_id = su.scene_id '
        "WHERE u.speaker_ref = ? AND s.lifecycle != 'tombstoned' ORDER BY u.start_ms DESC",
        (speaker_ref,),
    ).fetchall()
    if not rows:
        rows = con.execute(
            'SELECT u.utterance_id, u.start_ms, u.end_ms, su.scene_id FROM l1_scene_utterances su '
            'JOIN l1_scenes s ON s.scene_id = su.scene_id '
            'JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
            "WHERE su.effective_speaker_ref = ? AND s.lifecycle != 'tombstoned' ORDER BY u.start_ms DESC",
            (speaker_ref,),
        ).fetchall()
    keep: list[tuple[str, int, int, str]] = []
    scenes: list[str] = []
    for uid, s, e, sid in rows:
        if sid not in scenes:
            if len(scenes) >= MAX_SCENES:
                continue
            scenes.append(sid)
        keep.append((str(uid), int(s), int(e), str(sid)))
    return keep


def presence(ctx: _Ctx, person: dict[str, Any], claim_utts: list[tuple[str, int, int, str]]) -> dict[str, Any]:
    """Best presence evidence for `person` over the scenes the claimed voice speaks in (see module doc)."""
    own_ids = {u[0] for u in claim_utts}
    by_scene: dict[str, list[tuple[str, int, int, str]]] = defaultdict(list)
    for u in claim_utts:
        by_scene[u[3]].append(u)
    m_ms, m_kind = ctx.mentions(person['person_id']) if person.get('person_id') else ([], [])
    voices = list(ctx.voices(person['speaker_ref'])) if person.get('speaker_ref') else []
    voices = [v for v in voices if v[3] not in own_ids]  # an approved claim must not confirm itself
    v_starts = [v[0] for v in voices]
    departed_at = None
    if person.get('status') == 'departed':
        departed_at = person.get('departed_since_ms') or person.get('last_seen_ms')

    per_scene = []
    for sid, utts in by_scene.items():
        sc = ctx.scene(sid)
        s0, s1 = int(sc['start_ms']), int(sc['end_ms'])
        item: dict[str, Any] = {'scene_id': sid, 'date': sc['primary_date'], 'onsite': sc['onsite'],
                                'tier': 'unknown', 'points': 0.0}
        if departed_at is not None and s0 > int(departed_at):
            item.update(tier='departed', points=VETO, detail=f'left after {_day(int(departed_at))}')
            per_scene.append(item)
            continue
        # P speaking elsewhere at the same moment cannot also be this voice
        clash = None
        for _uid, us, ue, _ in utts:
            i = bisect.bisect_left(v_starts, us - 120_000)
            while i < len(voices) and voices[i][0] < ue:
                vs, ve, vsid, _vid = voices[i]
                if vsid != sid and min(ue, ve) - max(us, vs) >= OVERLAP_MIN_MS:
                    clash = vsid
                    break
                i += 1
            if clash:
                break
        if clash:
            item.update(tier='speaking_elsewhere', points=VETO, detail=f'same time in {clash}')
            per_scene.append(item)
            continue
        if any(v[2] == sid for v in voices):
            item.update(tier='voice_in_scene', points=2.0, detail='their own voice speaks in this scene')
            per_scene.append(item)
            continue
        lo = bisect.bisect_left(m_ms, s0 - NEAR_MS)
        hi = bisect.bisect_right(m_ms, s1 + NEAR_MS)
        near = list(zip(m_ms[lo:hi], m_kind[lo:hi], strict=True))
        title_in_call = [
            t for t, k in near if k == 'chat_title' and s0 - CHAT_TITLE_SLACK_MS <= t <= s1 + CHAT_TITLE_SLACK_MS
        ]
        half = 0.5 if sc['onsite'] else 1.0
        if title_in_call and not sc['onsite']:
            item.update(tier='call_peer', points=2.0, detail='1-on-1 DingTalk chat open during the call')
        elif near:
            item.update(tier='dingtalk_30min', points=1.0 * half,
                        detail=f'{len(near)} DingTalk sightings within 30 min'
                        + (' (in-room meeting)' if half < 1 else ''))
        else:
            d0 = dt.datetime.strptime(sc['primary_date'], '%Y-%m-%d').replace(tzinfo=LOCAL_TZ)
            day_lo, day_hi = int(d0.timestamp() * 1000), int(d0.timestamp() * 1000) + 86_400_000
            if bisect.bisect_left(m_ms, day_hi) > bisect.bisect_left(m_ms, day_lo):
                item.update(tier='dingtalk_same_day', points=0.5 * half, detail='seen in DingTalk that day')
        per_scene.append(item)

    vetoes = [x for x in per_scene if x['points'] <= VETO]
    best = max(per_scene, key=lambda x: x['points'], default=None)
    return {
        'points': VETO if vetoes else (best['points'] if best else 0.0),
        'tier': vetoes[0]['tier'] if vetoes else (best['tier'] if best else 'no_scenes'),
        'scenes': len(per_scene),
        'scenes_with_evidence': sum(1 for x in per_scene if x['points'] > 0),
        'vetoes': vetoes[:3],
        'best': best,
    }


# --------------------------------------------------------------------------------------------- scoring

def _voice_points(ev: dict[str, Any]) -> float:
    score, margin = float(ev.get('score') or 0), float(ev.get('margin') or 0)
    if score >= VOICE_STRONG_SCORE and margin >= VOICE_STRONG_MARGIN:
        return 2.0
    if score >= VOICE_WEAK_SCORE:
        return 1.0
    return 0.0


def score_claim(ctx: _Ctx, claim: dict[str, Any]) -> dict[str, Any]:
    """Itemized score for one claim row (dict with raw_speaker_key, speaker_ref, suggested_name, ...)."""
    try:
        evidence = json.loads(claim.get('evidence_json') or '[]')
    except ValueError:
        evidence = []
    evidence = [e for e in evidence if isinstance(e, dict) and e.get('kind') != 'score']
    if claim.get('suggested_ref') == 'spk:self' or any(e.get('kind') == 'self_bootstrap' for e in evidence):
        return {'kind': 'score', 'verdict': 'self', 'total': None, 'items': []}

    items: list[dict[str, Any]] = []
    voice = max((_voice_points(e) for e in evidence if e.get('kind') == 'win_voice_similarity'), default=0.0)
    if voice:
        v = next(e for e in evidence if e.get('kind') == 'win_voice_similarity')
        items.append({'category': 'voice', 'points': voice,
                      'detail': f"similarity {v.get('score')} lead {v.get('margin')}"})
    ctx_points = sum(CONTEXT_POINTS.get(k, 0.0) for k in {e.get('kind') for e in evidence})
    if ctx_points:
        kinds = sorted({str(e.get('kind')) for e in evidence if e.get('kind') in CONTEXT_POINTS})
        items.append({'category': 'context', 'points': min(3.0, ctx_points), 'detail': ', '.join(kinds)})
    person = None
    if ctx.dir is not None:
        pid = ctx.dir.by_ref.get(str(claim.get('suggested_ref') or ''))
        person = ctx.dir.people.get(pid) if pid else None
        if person is None:
            hit = ctx.dir.match(str(claim.get('suggested_name') or ''))
            person = hit[0] if hit else None
    # the name is checked now, not trusted from when the claim was made (older claims predate the directory)
    named = person is not None or ctx.dir is None or str(claim.get('suggested_name') or '') in ctx.registered
    details = {str(e.get('detail') or '') for e in evidence if e.get('kind') == 'self_intro_utterance'}
    if details & {'self_intro_utterance', 'self_intro_out_of_directory'}:
        items.append({'category': 'address', 'points': 2.0 if named else 1.0,
                      'detail': 'introduces themselves' + ('' if named else ' (name not in the directory)')})
    elif 'adjacent_vocative_address' in details and named:
        items.append({'category': 'address', 'points': 1.5, 'detail': 'addressed by name'})

    # a known voice outside the directory (樑山伯 never appears in DingTalk) still gets the voice checks
    target = person
    if target is None and str(claim.get('suggested_ref') or '').startswith('spk:'):
        target = {'person_id': None, 'speaker_ref': claim['suggested_ref'], 'status': 'active'}
    pres: dict[str, Any] | None = None
    if target is not None:
        pres = presence(ctx, target, _claim_utterances(ctx.con, str(claim['speaker_ref'])))
        if pres['points']:
            items.append({'category': 'presence', 'points': pres['points'],
                          'detail': f"{pres['tier']} ({pres['scenes_with_evidence']}/{pres['scenes']} scenes)"})

    total = round(sum(i['points'] for i in items), 2)
    positive = {i['category'] for i in items if i['points'] > 0}
    if any(i['points'] <= VETO for i in items):
        verdict = 'veto'
    elif total >= SUGGEST_AT and len(positive) >= 2:
        verdict = 'suggest_approve'
    elif total >= REVIEW_AT:
        verdict = 'review'
    else:
        verdict = 'weak'
    return {
        'kind': 'score', 'verdict': verdict, 'total': total, 'items': items,
        'person_id': person['person_id'] if person else None,
        'directory': None if ctx.dir is None else ('in_directory' if person else 'not_in_directory'),
        'presence': None if pres is None else {
            k: pres[k] for k in ('tier', 'scenes', 'scenes_with_evidence', 'vetoes')
        },
        'scored_at_ms': _now_ms(),
    }


def redact_score(score: dict[str, Any] | None, blocked_scene_ids: frozenset[str] | set[str]) -> dict[str, Any] | None:
    """A score safe for the cloud profile: vetoes that name a privacy-locked scene keep their tier and points
    but lose the scene ids, date and detail (presence is computed over every scene, locked ones included)."""
    if not score or not blocked_scene_ids:
        return score
    out = dict(score)
    pres = out.get('presence')
    if isinstance(pres, dict) and pres.get('vetoes'):
        vetoes = []
        for v in pres['vetoes']:
            text = f"{v.get('scene_id')} {v.get('detail')}"
            if any(b in text for b in blocked_scene_ids):
                v = {'tier': v.get('tier'), 'points': v.get('points'), 'scene_id': None, 'date': None,
                     'detail': 'involves a privacy-locked scene'}
            vetoes.append(v)
        out['presence'] = {**pres, 'vetoes': vetoes}
    return out


def score_pending_claims(con: sqlite3.Connection, *, candidate_ids: list[str] | None = None) -> dict[str, Any]:
    """Re-score pending claims (all, or the given ids) and store the result as the 'score' entry of evidence_json."""
    if not rfts.has_table(con, 'speaker_claim_candidates'):
        return {'scored': 0}
    ctx = _Ctx(con, load_directory(con))
    sql = ('SELECT candidate_id, raw_speaker_key, speaker_ref, suggested_name, suggested_ref, evidence_json '
           "FROM speaker_claim_candidates WHERE status = 'pending'")
    if candidate_ids is not None:
        sql += f" AND candidate_id IN ({','.join('?' * len(candidate_ids))})"
    rows = con.execute(sql, list(candidate_ids or ())).fetchall()
    cols = ('candidate_id', 'raw_speaker_key', 'speaker_ref', 'suggested_name', 'suggested_ref', 'evidence_json')
    verdicts: Counter[str] = Counter()
    updates = []
    for r in rows:
        claim = dict(zip(cols, r, strict=True))
        sc = score_claim(ctx, claim)
        verdicts[sc['verdict']] += 1
        try:
            ev = json.loads(claim['evidence_json'] or '[]')
        except ValueError:
            ev = []
        ev = [e for e in (ev if isinstance(ev, list) else []) if not (isinstance(e, dict) and e.get('kind') == 'score')]
        updates.append((json.dumps([*ev, sc], ensure_ascii=False), claim['candidate_id']))
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        # evidence only: updated_at_ms is left alone so a revert can still find the siblings an approval rejected
        con.executemany(
            "UPDATE speaker_claim_candidates SET evidence_json = ? WHERE candidate_id = ? AND status = 'pending'",
            updates,
        )
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    return {'scored': len(updates), 'verdicts': dict(verdicts), 'directory': len(ctx.dir) if ctx.dir else 0}


def backtest(
    con: sqlite3.Connection,
    *,
    statuses: tuple[str, ...] = ('approved', 'rejected', 'auto_applied'),
    verbose: bool = False,
) -> dict:
    """Score already-decided claims with today's rules (read-only) and compare with the decision.

    Lists the disagreements (approved but weak/vetoed, rejected but suggested); verbose lists every claim.
    """
    ctx = _Ctx(con, load_directory(con))
    ph = ','.join('?' * len(statuses))
    rows = con.execute(
        'SELECT candidate_id, raw_speaker_key, speaker_ref, suggested_name, suggested_ref, evidence_json, status '
        f'FROM speaker_claim_candidates WHERE status IN ({ph})', statuses
    ).fetchall()
    table: dict[str, Counter[str]] = defaultdict(Counter)
    listed = []
    for r in rows:
        claim = dict(zip(('candidate_id', 'raw_speaker_key', 'speaker_ref', 'suggested_name', 'suggested_ref',
                          'evidence_json', 'status'), r, strict=True))
        sc = score_claim(ctx, claim)
        table[claim['status']][sc['verdict']] += 1
        decided_yes = claim['status'] in ('approved', 'auto_applied')
        if verbose or (decided_yes and sc['verdict'] in ('veto', 'weak')) or (
            not decided_yes and sc['verdict'] == 'suggest_approve'
        ):
            listed.append({'candidate_id': claim['candidate_id'], 'raw_speaker_key': claim['raw_speaker_key'],
                                  'name': claim['suggested_name'], 'status': claim['status'],
                                  'verdict': sc['verdict'], 'total': sc['total'],
                                  'items': [f"{i['category']} {i['points']:+g}: {i['detail']}" for i in sc['items']]})
    return {'ok': True, 'claims': len(rows), 'by_status': {k: dict(v) for k, v in table.items()},
            'listed': listed[:200]}
