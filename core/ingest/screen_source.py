"""screen_source.py — the pluggable always-on desktop capture source behind reeng.db.

ReEng core never talks to a screen recorder itself. A screen source copies what a recorder captured (screen
frames, UI events, and the transcripts of its desktop audio) into reeng.db, and tells core the few facts it
needs about that data. Core works the same with no source at all.

`screen_source` in config.json picks the source:
    "none"         default; nothing is captured from the desktop (recordings, inbox and sensors still work)
    "<name>"       the package adapters/<name>/ whose `source` module defines `load(cfg) -> ScreenSource`

Writing a source: subclass ScreenSource in adapters/<name>/source.py, set the tags its rows carry, and override
the methods it supports. Every method has a working default that means "this source has none of that".
"""
from __future__ import annotations

import importlib
import os
import re
import sqlite3
import sys

NONE = 'none'
_NAME_RE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
_override: ScreenSource | None = None


class ScreenSource:
    """The 'none' source, and the interface every screen source implements."""

    name = NONE
    # Tags the source's rows carry in reeng.db. They are stored with the data, so a source never changes them.
    utterance_adapter: str | None = None    # l0_utterances.source_adapter of its desktop-audio transcript lines
    utterance_id_prefix: str | None = None  # their utterance_id is '<prefix><n>', n increasing (watermarks use n)
    mic_overlap_source: str | None = None   # media_overlaps.other_source of recordings aligned to its microphone
    # Labels in query results: an item's 'source', and '<utterance_label>_utterances' in counts
    utterance_label = 'desktop'
    screen_label = 'screen'
    # Files on this machine
    audio_dir: str | None = None     # its audio recordings; an utterance's audio_ref_json chunk_name is relative
    pending_dir: str | None = None   # its transcription queue; heavy ReEng work waits while the queue is long
    ffmpeg: str | None = None        # ffmpeg / ffprobe the source ships, used when config.json names none
    ffprobe: str | None = None

    def __init__(self, **attrs) -> None:
        """Attributes may be given here instead of in a subclass (tests and simple sources do)."""
        for k, v in attrs.items():
            if not hasattr(type(self), k):
                raise TypeError(f'unknown screen source attribute: {k}')
            setattr(self, k, v)

    def backlog(self) -> int:
        """How many recordings wait for transcription. ReEng defers CPU-heavy work while this is 4 or more."""
        if not self.pending_dir:
            return 0
        try:
            return len(os.listdir(self.pending_dir))
        except OSError:
            return 0

    def mic_recordings(self, win_from_ms: int, win_to_ms: int) -> list[tuple[int, str]]:
        """(start on WIN's clock in ms, path) of each microphone recording that starts in the range, oldest first.

        Core finds where a phone recording starts by matching its loudness against these.
        """
        return []

    def sync(self, con: sqlite3.Connection) -> dict:
        """Copy what is new since the last round into reeng.db. Each stream reports under its own key."""
        return {}

    def live_utterances(
        self,
        con: sqlite3.Connection,
        utc_from: int,
        utc_to: int,
        *,
        search_text: str | None = None,
        limit: int = 10_000,
        fetch_text: bool = True,
    ) -> list[dict]:
        """Transcript lines in [utc_from, utc_to) that the source has but reeng.db does not have yet.

        Each item has the keys of query results (reeng_query._fetch_reeng_utterances), with 'source' set to
        utterance_label.
        """
        return []

    def backfill_snapshot_paths(self, con: sqlite3.Connection, *, apps: list[str], limit: int) -> dict | None:
        """Add meta_json.snapshot_path (a screenshot) to these apps' frame spans that lack one. None: not supported."""
        return None


def _adapter_dirs() -> list[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    # adapters/ in the repo; once deployed, next to this file
    return [os.path.abspath(p) for p in (os.path.join(here, '..', '..', 'adapters'), os.path.join(here, 'adapters'))]


def load(name: str | None, cfg: dict | None = None) -> ScreenSource:
    """The source called `name` ('none' or an adapter package), set up from cfg."""
    name = (name or NONE).strip().lower()
    if name == NONE:
        return ScreenSource()
    if not _NAME_RE.match(name):
        raise ValueError(f'invalid screen_source: {name!r}')
    for d in _adapter_dirs():
        if os.path.isdir(d) and d not in sys.path:
            sys.path.insert(0, d)
    try:
        mod = importlib.import_module(f'{name}.source')
    except ModuleNotFoundError as e:
        raise ValueError(f'screen_source {name!r}: no adapters/{name}/source.py ({e})') from e
    src = mod.load(dict(cfg or {}))
    if not isinstance(src, ScreenSource):
        raise TypeError(f'screen_source {name!r}: load() did not return a ScreenSource')
    return src


def active(cfg: dict | None = None) -> ScreenSource:
    """The source config.json (or cfg) selects; use() replaces it."""
    if _override is not None:
        return _override
    if cfg is None:
        import reeng_query as rq  # reeng_query imports this module
        cfg = rq.load_ro_config()
    return load(cfg.get('screen_source'), cfg)


def use(source: ScreenSource | None) -> ScreenSource | None:
    """Make `source` the active one for this process (None: back to config.json). Returns the previous override."""
    global _override
    prev, _override = _override, source
    return prev
