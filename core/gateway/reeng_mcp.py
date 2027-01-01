"""reeng_mcp.py — zero-dependency JSON-RPC 2.0 MCP Server (stdio + Streamable HTTP) for ReEng.

Read-only by default (uses `reeng_query.open_ro` -> `?mode=ro` + `PRAGMA query_only=ON`).
Write tools are only registered and accepted when `--allow-write` / `allow_write=True` in `local` profile.
`cloud` profile enforces fail-closed read-only mode, a privacy-safe tool allowlist, L0 exclusion,
governance lock filtering, verbatim quote stripping, and secret/path scrubbing.
Never prints logs to stdout (stdout is strictly reserved for JSON-RPC messages in stdio mode).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
from typing import Any

if not __package__:  # run as a script: the package sets up the path for the imports below
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import gateway  # noqa: F401

import reeng_fts as rfts
import reeng_query as rq
from semantic import claim_scoring as sem_score
from semantic import collaboration as collab
from semantic import digital_twin as twin
from semantic import l3_engine as l3
from semantic import people_tools as ppl
from semantic import proactive_copilot as pro
from semantic import recompute as sem_recompute
from semantic import schema as sem_schema
from semantic import semantic_db as sdb
from semantic import semantic_query as sq
from semantic import speaker_claim as spk_claim
from semantic.ulid import new_ulid

from gateway import context_block as ctx_bus

try:
    from vault import sovereign_vault as svault
except ImportError:  # without numpy; the rest of the server needs only the standard library
    svault = None

SUPPORTED_PROTOCOL_VERSIONS = ('2025-06-18', '2025-03-26', '2024-11-05')
# JSON-RPC methods this (pre-2026-07-28, initialize-based) server implements.
# Anything else, e.g. the stateless-era `server/discover` probe, is answered
# -32601 so modern clients fall back to `initialize`.
IMPLEMENTED_METHODS = frozenset({'initialize', 'ping', 'tools/list', 'tools/call'})
PROTOCOL_VERSION = '2025-03-26'
SERVER_INFO = {'name': 'reeng-mcp', 'version': '0.5.6'}
VALID_PROFILES = ('local', 'cloud')
_CLOUD_MAX_RESULT_BYTES = 65536
_CLOUD_SCREEN_OCR_MAX_WINDOW_MS = 86_400_000
_CLOUD_EVIDENCE_MAX_BYTES = 24_576
_SPEAKER_REF_RE = re.compile(r'^spk:[a-zA-Z0-9_.:-]{1,80}$')

_CLOUD_READ_TOOL_NAMES = frozenset({
    'reeng_context_block',
    'reeng_search',
    'reeng_day_scenes',
    'reeng_scene_detail',
    'reeng_screen_ocr',
    'reeng_commitments_radar',
    'reeng_memory_facts',
    'reeng_pre_meeting_brief',
    'reeng_daily_report',
    'reeng_export_team_minutes',
    'reeng_twin_draft',
    'reeng_status',
    'reeng_speakers',
    'reeng_speaker_claims',
    'reeng_scene_speaker_samples',
    'reeng_evidence_context',
    'reeng_proactive_feed',
    'reeng_person_lookup',
    'reeng_speaker_context',
})

_CLOUD_PERMITTED_WRITE_TOOLS = frozenset({
    'reeng_rename_speaker',
    'reeng_resolve_speaker_claim',
    'reeng_propose_speaker_claim',
})

_READ_TOOLS = [
    {
        'name': 'reeng_search',
        'description': (
            'Search ReEng unified memory across Chinese/English speech, screen text/OCR, and L2 semantic '
            'summaries/todos.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': 'Search keywords (Chinese 2+ chars or English prefix).'},
                'scope': {'type': 'string', 'enum': ['all', 'audio', 'screen', 'semantic'], 'default': 'all'},
                'app_name': {'type': 'string', 'description': 'Optional app filter (e.g. chrome.exe, DingTalk.exe).'},
                'date_from': {'type': 'string', 'description': 'Optional start ISO date/datetime.'},
                'date_to': {'type': 'string', 'description': 'Optional end ISO date/datetime.'},
                'limit': {'type': 'integer', 'default': 20},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['query'],
        },
    },
    {
        'name': 'reeng_day_scenes',
        'description': (
            'List L1 semantic scenes (meetings, calls, chats, solo memos, commentary media) for a YYYY-MM-DD date.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'date': {'type': 'string', 'description': 'Calendar date YYYY-MM-DD.'},
                'hide_media_noise': {'type': 'boolean', 'default': True},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['date'],
        },
    },
    {
        'name': 'reeng_scene_detail',
        'description': (
            'Get full L1 scene metadata, L2 structured extraction (bullets/decisions/commitments/todos), and '
            'utterances.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'scene_id': {'type': 'string'},
                'include_utterances': {'type': 'boolean', 'default': True},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['scene_id'],
        },
    },
    {
        'name': 'reeng_commitments_radar',
        'description': (
            'Query bidirectional commitments (i_owe / owed_to_me) and action items with evidence timestamps.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'direction': {
                    'type': 'string', 'enum': ['all', 'i_owe', 'owed_to_me', 'third_party'], 'default': 'all',
                },
                'status': {
                    'type': 'string', 'enum': ['open', 'done', 'dismissed', 'superseded', 'all'], 'default': 'open',
                },
                'person': {'type': 'string', 'description': 'Optional filter on promisor/promisee/owner name or ref.'},
                'date_from': {'type': 'string'},
                'date_to': {'type': 'string'},
                'include_action_items': {'type': 'boolean', 'default': True},
                'limit': {'type': 'integer', 'default': 50},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_screen_summary',
        'description': 'Summarize desktop app and browser usage spans for a YYYY-MM-DD date.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'date': {'type': 'string'},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['date'],
        },
    },
    {
        'name': 'reeng_screen_ocr',
        'description': (
            'Browse non-redacted screen OCR / UI text chronologically by time range (from_iso/to_iso), YYYY-MM-DD '
            'date, or scene_id, with optional app_name, keyword filter, and consecutive frame deduplication.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'from_iso': {'type': 'string', 'description': 'Start ISO date/datetime (parsed in tz when naive).'},
                'to_iso': {'type': 'string', 'description': 'End ISO date/datetime (parsed in tz when naive).'},
                'date': {
                    'type': 'string',
                    'description': (
                        'Shortcut YYYY-MM-DD calendar date (used when from_iso/to_iso and scene_id are omitted).'
                    ),
                },
                'scene_id': {
                    'type': 'string', 'description': 'Optional L1 scene_id; automatically uses that scene time window.',
                },
                'app_name': {
                    'type': 'string',
                    'description': 'Optional case-insensitive app substring filter (e.g. DingTalk, chrome).',
                },
                'query': {
                    'type': 'string', 'description': 'Optional keyword filter within the selected time/app window.',
                },
                'capture_kind': {'type': 'string', 'enum': ['all', 'frame', 'ui_event'], 'default': 'all'},
                'only_with_text': {'type': 'boolean', 'default': True},
                'dedupe': {
                    'type': 'boolean', 'default': True,
                    'description': 'Merge consecutive spans with identical app/title/text.',
                },
                'max_chars': {
                    'type': 'integer', 'default': 800,
                    'description': 'Max OCR characters per returned item (clamped 100..1500 in cloud mode).',
                },
                'limit': {
                    'type': 'integer', 'default': 30,
                    'description': 'Max returned items (clamped 1..50 in cloud mode).',
                },
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_timeline',
        'description': 'Read chronological utterances between from_iso and to_iso.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'from_iso': {'type': 'string'},
                'to_iso': {'type': 'string'},
                'limit': {'type': 'integer', 'default': 200},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['from_iso', 'to_iso'],
        },
    },
    {
        'name': 'reeng_status',
        'description': 'Get ReEng database counts and L1/L2 semantic pipeline status.',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
    {
        'name': 'reeng_memory_facts',
        'description': (
            'Query bi-temporal L3 memory_facts with point-in-time as_of, CJK FTS search, history, and entity filtering.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string'},
                'subject': {'type': 'string'},
                'fact_type': {
                    'type': 'string',
                    'enum': [
                        'decision', 'commitment', 'action_item', 'entity_fact', 'preference', 'open_question',
                        'commentary_insight',
                    ],
                },
                'status': {
                    'type': 'string', 'enum': ['active', 'superseded', 'retracted', 'resolved', 'all'],
                    'default': 'active',
                },
                'as_of': {'type': 'string', 'description': 'Optional ISO date/datetime for point-in-time query.'},
                'include_history': {'type': 'boolean', 'default': False},
                'limit': {'type': 'integer', 'default': 50},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_pre_meeting_brief',
        'description': 'Generate a 10-second evidence-backed pre-meeting briefing for a colleague and/or project.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'person': {'type': 'string'},
                'project': {'type': 'string'},
                'days': {'type': 'integer', 'default': 30},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_daily_report',
        'description': 'Generate an evidence-backed daily report, weekly report, or morning commitments radar.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mode': {'type': 'string', 'enum': ['daily', 'weekly', 'morning'], 'default': 'daily'},
                'date': {'type': 'string', 'description': 'YYYY-MM-DD (defaults to today).'},
                'days': {'type': 'integer', 'default': 1},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_export_team_minutes',
        'description': (
            'Export sanitized zero-leak team meeting minutes in Markdown or DingTalk Doc format (excludes '
            'private/locked/complaint content and verbatim quotes).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'scene_ids': {'type': 'array', 'items': {'type': 'string'}},
                'date': {'type': 'string'},
                'format': {'type': 'string', 'enum': ['markdown', 'dingtalk_doc'], 'default': 'markdown'},
                'allow_private_scenes': {'type': 'boolean', 'default': False},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_speakers',
        'description': (
            'List known and observed speakers (named and unnamed) with scene counts and pending claim counts.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'only_unnamed': {
                    'type': 'boolean', 'default': False, 'description': 'Only show unnamed speakers awaiting naming.',
                },
                'query': {'type': 'string', 'description': 'Optional filter matching speaker_ref or display_name.'},
                'limit': {'type': 'integer', 'default': 50},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_speaker_claims',
        'description': (
            'List audio-visual cross-modal speaker identity claim candidates (e.g. pending spk:win:* or spk:mobile:* '
            'hints).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'status': {
                    'type': 'string', 'enum': ['pending', 'auto_applied', 'approved', 'rejected', 'all'],
                    'default': 'pending',
                },
                'limit': {'type': 'integer', 'default': 50},
            },
        },
    },
    {
        'name': 'reeng_person_lookup',
        'description': (
            'Look up a colleague in the people directory built from DingTalk (real name, nickname, OCR variant or '
            'pinyin homophone): department, title, status (departed), linked voices, sightings per day, topic words '
            'and speaker claims naming them. Never returns screen text.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'name': {'type': 'string', 'description': 'Real name, nickname (花名) or a spoken/ASR form of it.'},
                'recent_days': {'type': 'integer', 'default': 30,
                                'description': 'Window for per-day sightings (1..90).'},
            },
            'required': ['name'],
        },
    },
    {
        'name': 'reeng_speaker_context',
        'description': (
            'Everything about one voice (speaker_ref) for identifying it: registry name, the person it is linked to, '
            'short samples across scenes, its speaker claims with itemized scores (voice / context / address / '
            'presence). Pass names to score "could this voice be X?" from voice and presence evidence, read-only.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'speaker_ref': {'type': 'string', 'description': 'e.g. spk:wincl:31 or spk:mobile:iphone:2'},
                'names': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Up to 5 people to check.'},
                'samples': {'type': 'integer', 'default': 6, 'description': 'Sample sentences (1..8 in cloud mode).'},
                'max_chars_per_sample': {'type': 'integer', 'default': 120},
            },
            'required': ['speaker_ref'],
        },
    },
    {
        'name': 'reeng_scene_speaker_samples',
        'description': (
            'Return 3-5 representative short utterance snippets per speaker in a non-private scene for speaker '
            'identification & naming (never dumps full transcript).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'scene_id': {'type': 'string', 'description': 'Target L1 scene_id.'},
                'samples_per_speaker': {
                    'type': 'integer', 'default': 4,
                    'description': 'Snippets per speaker (clamped 1..5 in cloud mode).',
                },
                'max_chars_per_sample': {
                    'type': 'integer', 'default': 120,
                    'description': 'Max chars per snippet (clamped 40..160 in cloud mode).',
                },
                'only_unnamed': {'type': 'boolean', 'default': False, 'description': 'Only include unnamed speakers.'},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['scene_id'],
        },
    },
    {
        'name': 'reeng_evidence_context',
        'description': (
            'Check the original L0 wording behind a memory fact or utterance: returns the utterances of its '
            'non-private '
            'scene within ±window_seconds of the fact evidence (fact_id) or of one utterance (scene_id + '
            'utterance_id), '
            'with speakers, timestamps, and gaps. Use it before treating an L2/L3 claim as settled.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'fact_id': {
                    'type': 'string',
                    'description': 'memory_facts fact_id from reeng_memory_facts or reeng_context_block.',
                },
                'scene_id': {'type': 'string', 'description': 'L1 scene_id; use together with utterance_id.'},
                'utterance_id': {
                    'type': 'string', 'description': 'Anchor utterance_id within scene_id (e.g. from evidence_refs).',
                },
                'window_seconds': {
                    'type': 'integer', 'default': 45,
                    'description': 'Context before and after the anchor (clamped 30..60 in cloud mode).',
                },
                'max_chars_per_utterance': {
                    'type': 'integer', 'default': 300,
                    'description': 'Max chars per utterance (clamped 40..300 in cloud mode).',
                },
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_proactive_feed',
        'description': (
            'Read recent proactive dispatches (09:00 morning commitments radar, 18:30 daily report, and auto-triggered '
            '10-second pre-meeting briefs).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'trigger_kind': {
                    'type': 'string', 'enum': ['all', 'morning_radar', 'evening_report', 'pre_meeting_brief'],
                    'default': 'all',
                },
                'limit': {'type': 'integer', 'default': 20},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_context_block',
        'description': (
            'Build a <250ms token-budgeted Context Block using 4-table RRF recall across L3 facts, L2 scenes, L0 '
            'utterances, and OCR.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'default': ''},
                'budget_tokens': {'type': 'integer', 'default': 1200},
                'app_name': {'type': 'string'},
                'scene_id': {'type': 'string'},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_twin_persona',
        'description': (
            'Read Digital Twin persona profile, 3-layer memory snapshot, and action audit summary (read-only).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'default': ''},
                'profile_key': {'type': 'string', 'default': 'default'},
                'include_audit': {'type': 'boolean', 'default': True},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_twin_draft',
        'description': (
            'Generate a local memory-grounded reply or Q&A draft via the Digital Twin proxy (read-only, zero external '
            'execution).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'prompt': {'type': 'string'},
                'mode': {'type': 'string', 'enum': ['reply', 'qa', 'copilot'], 'default': 'reply'},
                'audience': {'type': 'string', 'default': 'internal'},
                'budget_tokens': {'type': 'integer', 'default': 900},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
            'required': ['prompt'],
        },
    },
    {
        'name': 'reeng_vault_verify',
        'description': (
            'Verify a ReEng Sovereign Vault v1 directory checksums, immutable events, and optional 100% parity against '
            'reeng.db.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'vault_dir': {'type': 'string'},
                'compare_current_db': {'type': 'boolean', 'default': True},
                'verify_rows': {'type': 'boolean', 'default': True},
            },
            'required': ['vault_dir'],
        },
    },
    {
        'name': 'reeng_recompute_plan',
        'description': (
            'Dry-run plan for multimodal model hot-swap recomputation across L1/L2/L3/Twin/FTS (and optional '
            'ASR/OCR/Diarize).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'profile_name': {'type': 'string'},
                'llm_model': {'type': 'string'},
                'llm_url': {'type': 'string'},
                'layers': {'type': 'array', 'items': {'type': 'string'}},
                'dates': {'type': 'array', 'items': {'type': 'string'}},
                'since_date': {'type': 'string'},
                'force': {'type': 'boolean', 'default': False},
                'tz': {'type': 'string', 'enum': ['display', 'utc', 'local'], 'default': 'display'},
            },
        },
    },
    {
        'name': 'reeng_recompute_runs',
        'description': 'List historical model hot-swap recompute runs and their rollback status.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer', 'default': 20},
            },
        },
    },
]

_WRITE_TOOLS = [
    {
        'name': 'reeng_apply_override',
        'description': (
            'Record an idempotent user override (split_scene, merge_scenes, override_type, override_governance, '
            'review_l2_item, revert_override).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'op_type': {
                    'type': 'string',
                    'enum': [
                        'split_scene', 'merge_scenes', 'override_type', 'override_governance', 'review_l2_item',
                        'revert_override',
                    ],
                },
                'target_scene_id': {'type': ['string', 'null']},
                'payload': {'type': 'object'},
                'override_id': {'type': 'string'},
            },
            'required': ['op_type', 'payload'],
        },
    },
    {
        'name': 'reeng_rename_speaker',
        'description': 'Claim or rename a speaker in speaker_registry (zero L1/L2 recompute on rename-only).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'speaker_ref': {'type': 'string'},
                'display_name': {'type': 'string'},
                'bind_raw_keys': {'type': 'array', 'items': {'type': 'string'}},
                'is_self': {'type': 'boolean', 'default': False},
            },
            'required': ['speaker_ref', 'display_name'],
        },
    },
    {
        'name': 'reeng_request_media_notes',
        'description': 'Enqueue on-demand educational takeaways extraction (media_notes_on_demand) for a media scene.',
        'inputSchema': {
            'type': 'object',
            'properties': {'scene_id': {'type': 'string'}},
            'required': ['scene_id'],
        },
    },
    {
        'name': 'reeng_resolve_speaker_claim',
        'description': (
            'Approve or reject a speaker claim candidate (1-click claim triggers speaker alias & scene rebind).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'candidate_id': {'type': 'string'},
                'approve': {'type': 'boolean'},
                'target_speaker_ref': {'type': 'string'},
            },
            'required': ['candidate_id', 'approve'],
        },
    },
    {
        'name': 'reeng_review_vocab',
        'description': 'Approve, reject, pin, or archive a vocab_candidates term for L2 prompt & ASR hotword feedback.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'candidate_id': {'type': 'string'},
                'action': {'type': 'string', 'enum': ['approve', 'reject', 'pin', 'archive']},
                'canonical_term': {'type': 'string'},
                'surface_variant': {'type': 'string'},
            },
            'required': ['candidate_id', 'action'],
        },
    },
    {
        'name': 'reeng_twin_propose_action',
        'description': (
            'Propose a tiered Digital Twin action (T0_READ, T1_DRAFT_LOCAL, T2_LOCAL_MUTATE pending approval; '
            'T3_EXTERNAL_EXEC fails closed).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'tier': {
                    'type': 'string', 'enum': ['T0_READ', 'T1_DRAFT_LOCAL', 'T2_LOCAL_MUTATE', 'T3_EXTERNAL_EXEC'],
                },
                'action_type': {'type': 'string'},
                'payload': {'type': 'object'},
                'target_scope': {'type': 'string', 'default': ''},
                'reason': {'type': 'string', 'default': ''},
            },
            'required': ['tier', 'action_type'],
        },
    },
    {
        'name': 'reeng_twin_decide_action',
        'description': 'Approve or reject a pending Digital Twin action (T3_EXTERNAL_EXEC stays permanently blocked).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'action_id': {'type': 'string'},
                'decision': {'type': 'string', 'enum': ['approve', 'reject']},
                'reason': {'type': 'string', 'default': ''},
            },
            'required': ['action_id', 'decision'],
        },
    },
    {
        'name': 'reeng_vault_export',
        'description': (
            'Export reeng.db into a portable, verifiable ReEng Sovereign Vault v1 directory (auto parquet/jsonl.gz + '
            'events.jsonl).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'out_dir': {'type': 'string'},
                'table_format': {'type': 'string', 'enum': ['auto', 'parquet', 'jsonl.gz'], 'default': 'auto'},
                'include_media': {'type': 'boolean', 'default': False},
                'l0_only': {'type': 'boolean', 'default': False},
                'since_iso': {'type': 'string'},
                'overwrite': {'type': 'boolean', 'default': False},
            },
            'required': ['out_dir'],
        },
    },
    {
        'name': 'reeng_recompute_rollback',
        'description': (
            'Losslessly roll back a model hot-swap recompute run by run_id, restoring previous active L2/L3/Twin state.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'run_id': {'type': 'string'},
            },
            'required': ['run_id'],
        },
    },
]

_WRITE_TOOLS.append({
    'name': 'reeng_propose_speaker_claim',
    'description': (
        'Propose "this voice is person X" as a pending speaker claim for the user to review, with your evidence. '
        'Only CAM++ voices (spk:wincl:N, spk:mobile:<device>:N); never screen-source buckets (spk:win:*, spk:sp:*), '
        'never the user. X must be in the people directory or a named voice. Claims the user rejected are not '
        're-proposed. Approval stays with the user via reeng_resolve_speaker_claim.'
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'speaker_ref': {'type': 'string'},
            'name': {'type': 'string', 'description': 'Real name or nickname; stored as the real name.'},
            'reason': {'type': 'string', 'description': 'The evidence, 8..300 characters.'},
            'scene_ids': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Up to 5 supporting scenes.'},
        },
        'required': ['speaker_ref', 'name', 'reason'],
    },
})
_WRITE_TOOL_NAMES = frozenset(t['name'] for t in _WRITE_TOOLS)


def _opt_int(val: Any, default: int) -> int:
    return default if val is None else int(val)


def _typed_booleans(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """The tool's boolean arguments as real booleans; a null is left out, so the default applies."""
    tool = next(t for t in (*_READ_TOOLS, *_WRITE_TOOLS) if t['name'] == name)
    out = dict(args)
    for key, prop in tool['inputSchema'].get('properties', {}).items():
        if prop.get('type') != 'boolean' or key not in out:
            continue
        if out[key] is None:
            del out[key]
        else:
            out[key] = sdb.strict_bool(out[key], key)
    return out


def _clamp_int(val: int, low: int, high: int) -> int:
    return max(low, min(high, int(val)))


# What a cloud client cannot use of an evidence ref; it was a fifth of its answers. Who, when and the ids that
# reeng_evidence_context takes stay.
_CLOUD_REF_DROPS = frozenset({'quote_hash', 'end_ms', 'ts_precision', 'channel'})
# Bookkeeping of the pipeline, which no cloud tool takes as an argument
_CLOUD_DROPS = frozenset({'quote_exact', 'fact_key', 'recorded_at_ms', 'source_item_id', 'scene_type_confidence'})
# Left out while they hold the usual value: every row of a list would repeat it
_CLOUD_DEFAULTS: dict[str, Any] = {
    'lifecycle': 'sealed', 'tx_state': 'complete', 'extraction_status': 'ok', 'modality': 'binding_decision',
    'media_subtype': None, 'has_user_commentary': False, 'has_media_notes': False, 'spans_midnight': False,
    'decisions_count': 0, 'commitments_count': 0, 'action_items_count': 0, 'open_questions_count': 0,
    'commentary_notes_count': 0, 'linked_commitment_id': None, 'due_raw': None, 'due_iso': None, 'scope': None,
    'rationale': None, 'valid_to_ms': None, 'valid_to_iso': None, 'superseded_by': None, 'trust_inferred': False,
}


def _in_cloud_answer(key: str, value: Any, obj: dict[str, Any]) -> bool:
    if key in _CLOUD_DROPS or (key in _CLOUD_DEFAULTS and value == _CLOUD_DEFAULTS[key]):
        return False
    return not (key.endswith('_ms') and obj.get(f'{key[:-3]}_iso'))  # the readable time says the same


def _sanitize_cloud_value(obj: Any) -> Any:
    """Drop verbatim quotes and what a cloud client cannot use, scrub inline secrets and local paths."""
    if isinstance(obj, str):
        return collab._scrub_export_text(obj)
    if isinstance(obj, list):
        return [_sanitize_cloud_value(item) for item in obj]
    if isinstance(obj, dict):
        if 'quote_hash' in obj:
            obj = {k: v for k, v in obj.items() if k not in _CLOUD_REF_DROPS}
        if {'fact_id', 'meta', 'evidence'} <= obj.keys():  # `meta` repeats fields of the fact, every ref its scene
            scene = ('scene_id', obj.get('source_scene_id'))
            obj = {
                **obj,
                'meta': {k: v for k, v in obj['meta'].items() if k not in obj},
                'evidence': [dict(kv for kv in ref.items() if kv != scene) for ref in obj['evidence']],
            }
        return {k: _sanitize_cloud_value(v) for k, v in obj.items() if _in_cloud_answer(k, v, obj)}
    return obj


def _validate_cloud_speaker_ref(ref: str) -> str:
    sref = str(ref or '').strip()
    if not sref or not _SPEAKER_REF_RE.match(sref):
        raise ValueError(f'invalid speaker_ref format: {ref!r}')
    if sref in ('spk:self', 'spk:unknown'):
        raise PermissionError(f'cloud profile forbids modifying reserved speaker_ref: {sref}')
    return sref


def _validate_cloud_display_name(name: str) -> str:
    dname = str(name or '').strip()
    if not dname or len(dname) > 40:
        raise ValueError('display_name must be 1..40 characters')
    if any(ord(ch) < 32 for ch in dname):
        raise ValueError('display_name must not contain control characters')
    if collab._scrub_export_text(dname) != dname:
        raise ValueError('display_name contains disallowed path or secret pattern')
    return dname


def _speaker_ref_is_self(con: sqlite3.Connection, ref: str) -> bool:
    if ref == 'spk:self':
        return True
    if not rfts.has_table(con, 'speaker_registry'):
        return False
    row = con.execute('SELECT is_self FROM speaker_registry WHERE speaker_ref = ?', (ref,)).fetchone()
    return bool(row and row['is_self'])


def _speaker_ref_exists(con: sqlite3.Connection, ref: str) -> bool:
    lookups = (
        ('speaker_registry', 'SELECT 1 FROM speaker_registry WHERE speaker_ref = ? LIMIT 1', (ref,)),
        (
            'l1_scene_utterances',
            'SELECT 1 FROM l1_scene_utterances su JOIN l1_scenes s ON s.scene_id = su.scene_id '
            "WHERE su.effective_speaker_ref = ? AND s.lifecycle != 'tombstoned' LIMIT 1",
            (ref,),
        ),
        ('l0_utterances', 'SELECT 1 FROM l0_utterances WHERE speaker_ref = ? LIMIT 1', (ref,)),
        (
            'speaker_claim_candidates',
            'SELECT 1 FROM speaker_claim_candidates WHERE speaker_ref = ? OR suggested_ref = ? LIMIT 1',
            (ref, ref),
        ),
    )
    return any(rfts.has_table(con, table) and con.execute(sql, params).fetchone() for table, sql, params in lookups)


def _record_cloud_write_audit(
    con: sqlite3.Connection,
    *,
    action_type: str,
    target_scope: str,
    payload: dict[str, Any],
    result: dict[str, Any],
    reason: str,
    requested_by: str = 'cloud_mcp',
) -> str:
    now_ms = int(time.time() * 1000)
    aid = new_ulid('tact_', ts_ms=now_ms)
    con.execute(
        'INSERT INTO twin_action_audit '
        '(action_id, tier, action_type, payload_json, target_scope, status, reason, evidence_json, requested_by, '
        'created_at_ms, decided_at_ms, executed_at_ms, result_json) '
        "VALUES (?, 'T2_LOCAL_MUTATE', ?, ?, ?, 'executed', ?, '[]', ?, ?, ?, ?, ?)",
        (
            aid,
            action_type,
            json.dumps(payload, ensure_ascii=False),
            target_scope,
            reason,
            requested_by,
            now_ms,
            now_ms,
            now_ms,
            json.dumps(result, ensure_ascii=False),
        ),
    )
    con.commit()
    return aid


_PAGE_TEXT_CHUNK_CHARS = 2000
_RESULT_PAGE_PROP = {
    'type': 'integer',
    'minimum': 1,
    'description': 'Page of a result that exceeded the response size limit; see pagination.next_page in the response.',
}


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def _json_size(obj: Any) -> int:
    return len(_dumps(obj).encode('utf-8'))


def _shrink_unit(obj: Any, budget: int) -> Any:
    """Cut the strings inside one oversized list item until it fits `budget` bytes, or omit it."""
    cap = 1000
    while cap >= 20:
        def cut(v: Any, c: int = cap) -> Any:
            if isinstance(v, str):
                return v if len(v) <= c else v[:c] + '…'
            if isinstance(v, list):
                return [cut(x) for x in v]
            if isinstance(v, dict):
                return {k: cut(x) for k, x in v.items()}
            return v

        small = cut(obj)
        if isinstance(small, dict):
            small = {**small, '_truncated': True}
        if _json_size(small) <= budget:
            return small
        cap //= 2
    return {'_omitted': True, 'reason': 'item_exceeds_max_result_bytes'}


def _paginate_result(res: dict[str, Any], max_bytes: int, page: int) -> dict[str, Any]:
    """Split an oversized tool result into pages that keep every scalar field on each page.

    Lists (and long strings) reached through nested dicts are cut into contiguous slices; each page
    carries `pagination` with the slice of every split field, so the result stays valid structured JSON.
    """
    units: list[tuple[tuple[str, ...], str, Any]] = []

    def strip(obj: Any, path: tuple[str, ...]) -> Any:
        if isinstance(obj, dict):
            return {k: strip(v, (*path, str(k))) for k, v in obj.items()}
        if isinstance(obj, list):
            units.extend((path, 'list', item) for item in obj)
            return []
        if isinstance(obj, str) and len(obj) > _PAGE_TEXT_CHUNK_CHARS:
            step = _PAGE_TEXT_CHUNK_CHARS
            units.extend((path, 'text', obj[i : i + step]) for i in range(0, len(obj), step))
            return ''
        return obj

    skeleton = strip(res, ())
    paths: dict[tuple[str, ...], dict[str, Any]] = {}
    for path, kind, _ in units:
        part = paths.setdefault(path, {'path': '.'.join(path), 'kind': kind, 'total': 0, 'offset': 0, 'count': 0})
        part['total'] += 1
    big = 10 ** 9
    meta_reserve = _json_size({
        'pagination': {
            'page': big, 'total_pages': big, 'next_page': big, 'max_result_bytes': big,
            'parts': [{**p, 'offset': big, 'count': big} for p in paths.values()],
            'hint': 'Call the same tool with the same arguments plus result_page=<next_page> for the rest.',
        },
    })
    avail = max_bytes - _json_size(skeleton) - meta_reserve
    if avail < 64:
        return {'ok': False, 'error': 'result_metadata_exceeds_max_result_bytes', 'max_result_bytes': max_bytes}

    pages: list[list[tuple[tuple[str, ...], str, Any]]] = [[]]
    used = 0
    for path, kind, payload in units:
        size = _json_size(payload) + 1
        if size > avail:
            payload = _shrink_unit(payload, avail - 1) if kind == 'list' else payload[: max(1, avail // 8)] + '…'
            size = _json_size(payload) + 1
        if used + size > avail and pages[-1]:
            pages.append([])
            used = 0
        pages[-1].append((path, kind, payload))
        used += size

    total_pages = len(pages)
    if not 1 <= page <= total_pages:
        return {
            'ok': False, 'error': 'result_page_out_of_range',
            'pagination': {'page': page, 'total_pages': total_pages},
        }

    offsets: dict[tuple[str, ...], int] = dict.fromkeys(paths, 0)
    for earlier in pages[: page - 1]:
        for path, _, _ in earlier:
            offsets[path] += 1
    out = skeleton
    slices: dict[tuple[str, ...], list[Any]] = {}
    for path, _, payload in pages[page - 1]:
        slices.setdefault(path, []).append(payload)
    for path, part in paths.items():
        got = slices.get(path, [])
        node = out
        for key in path[:-1]:
            node = node[key]
        if path:
            node[path[-1]] = got if part['kind'] == 'list' else ''.join(got)
        part['offset'] = offsets[path]
        part['count'] = len(got)
    out['pagination'] = {
        'page': page,
        'total_pages': total_pages,
        'next_page': page + 1 if page < total_pages else None,
        'max_result_bytes': max_bytes,
        'parts': list(paths.values()),
        'hint': 'Call the same tool with the same arguments plus result_page=<next_page> for the rest.',
    }
    return out


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {'jsonrpc': '2.0', 'id': req_id, 'result': result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}}


class ReEngMCPServer:
    """In-process + stdio + Streamable HTTP JSON-RPC 2.0 MCP Server for ReEng."""

    def __init__(
        self,
        db_path: str,
        *,
        cfg: dict[str, Any] | None = None,
        allow_write: bool = False,
        profile: str = 'local',
        cloud_write_tools: set[str] | frozenset[str] | list[str] | None = None,
        max_result_bytes: int | None = None,
    ) -> None:
        prof = str(profile or 'local').strip().lower()
        if prof not in VALID_PROFILES:
            raise ValueError(f'invalid MCP profile: {profile!r} (expected one of {VALID_PROFILES})')
        if prof == 'cloud' and allow_write:
            raise ValueError('cloud profile forbids allow_write=True (use scoped cloud_write_tools instead)')
        c_writes = frozenset(str(t).strip() for t in (cloud_write_tools or ()) if str(t).strip())
        disallowed = c_writes - _CLOUD_PERMITTED_WRITE_TOOLS
        if disallowed:
            raise ValueError(
                f'disallowed cloud_write_tools: {sorted(disallowed)} (permitted: '
                f'{sorted(_CLOUD_PERMITTED_WRITE_TOOLS)})'
            )
        self.db_path = db_path
        self.cfg = cfg or rq.load_ro_config()
        self.profile = prof
        self.allow_write = bool(allow_write) if prof == 'local' else False
        self.cloud_write_tools: frozenset[str] = c_writes if prof == 'cloud' else frozenset()
        if max_result_bytes is not None:
            self.max_result_bytes: int | None = max(512, int(max_result_bytes))
        else:
            self.max_result_bytes = _CLOUD_MAX_RESULT_BYTES if prof == 'cloud' else None

    def active_tools(self) -> list[dict[str, Any]]:
        if self.profile == 'cloud':
            base = [t for t in _READ_TOOLS if t['name'] in _CLOUD_READ_TOOL_NAMES]
            if self.cloud_write_tools:
                base += [t for t in _WRITE_TOOLS if t['name'] in self.cloud_write_tools]
        else:
            base = list(_READ_TOOLS) + (list(_WRITE_TOOLS) if self.allow_write else [])
        if self.max_result_bytes is not None:
            base = [
                {**t, 'inputSchema': {
                    **t['inputSchema'],
                    'properties': {**t['inputSchema'].get('properties', {}), 'result_page': _RESULT_PAGE_PROP},
                }}
                for t in base
            ]
        return base

    def active_tool_names(self) -> frozenset[str]:
        return frozenset(t['name'] for t in self.active_tools())

    def _open_ro(self) -> sqlite3.Connection:
        return rq.open_ro(self.db_path)

    def _open_rw(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA busy_timeout = 5000')
        con.execute('PRAGMA foreign_keys = ON')
        sem_schema.ensure_semantic_schema(con)
        if con.in_transaction:
            con.commit()
        return con

    def _date_bounds(self, date_from: str | None, date_to: str | None, tz: dt.tzinfo) -> tuple[int | None, int | None]:
        utc_from = rq.parse_iso_ms(date_from, tz) if date_from else None
        utc_to = None
        if date_to:
            s = date_to.strip()
            if len(s) == 10 and s[4] == '-' and s[7] == '-':
                d = dt.datetime.strptime(s, '%Y-%m-%d').replace(tzinfo=tz) + dt.timedelta(days=1)
                utc_to = int(d.timestamp() * 1000)
            else:
                utc_to = rq.parse_iso_ms(s, tz)
        return utc_from, utc_to

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name in _WRITE_TOOL_NAMES:
            is_cloud = self.profile == 'cloud'
            if is_cloud:
                if name not in self.cloud_write_tools:
                    raise PermissionError(f'write tool {name!r} disabled in cloud profile')
            elif not self.allow_write:
                raise PermissionError(f'write tool {name!r} disabled (server started in read-only mode)')
            con = self._open_rw()
            try:
                if name == 'reeng_apply_override':
                    return sdb.apply_user_override(
                        con,
                        op_type=str(args['op_type']),
                        target_scene_id=args.get('target_scene_id'),
                        payload=dict(args['payload']),
                        origin_device='mcp',
                        override_id=args.get('override_id'),
                    )
                if name == 'reeng_rename_speaker':
                    if is_cloud:
                        if args.get('is_self', False):
                            raise PermissionError('cloud profile forbids setting is_self=True')
                        if args.get('bind_raw_keys'):
                            raise PermissionError(
                                'cloud profile forbids bind_raw_keys; use reeng_resolve_speaker_claim or local tool'
                            )
                        sref = _validate_cloud_speaker_ref(str(args['speaker_ref']))
                        dname = _validate_cloud_display_name(str(args['display_name']))
                        if _speaker_ref_is_self(con, sref):
                            raise PermissionError('cloud profile forbids modifying self speaker')
                        if not _speaker_ref_exists(con, sref):
                            raise KeyError(f'speaker_ref not found in database: {sref}')
                        prev_row = con.execute(
                            'SELECT display_name FROM speaker_registry WHERE speaker_ref = ?', (sref,)
                        ).fetchone()
                        before_name = str(prev_row['display_name']) if prev_row is not None else None
                        res = sdb.rename_speaker(con, sref, dname, bind_raw_keys=None, is_self=False)
                        aid = _record_cloud_write_audit(
                            con,
                            action_type='cloud_speaker_rename',
                            target_scope=sref,
                            payload={'speaker_ref': sref, 'before_name': before_name, 'after_name': dname},
                            result=res,
                            reason='cloud_mcp_speaker_rename',
                        )
                        return _sanitize_cloud_value({**res, 'before_name': before_name, 'audit_action_id': aid})
                    return sdb.rename_speaker(
                        con,
                        str(args['speaker_ref']),
                        str(args['display_name']),
                        bind_raw_keys=args.get('bind_raw_keys'),
                        is_self=args.get('is_self', False),
                    )
                if name == 'reeng_request_media_notes':
                    return sdb.enqueue_media_notes_job(con, str(args['scene_id']))
                if name == 'reeng_resolve_speaker_claim':
                    if is_cloud:
                        cid = str(args['candidate_id'] or '').strip()
                        if not cid:
                            raise ValueError('candidate_id is required')
                        approve = args['approve']
                        tref_raw = args.get('target_speaker_ref')
                        tref = _validate_cloud_speaker_ref(str(tref_raw)) if tref_raw else None
                        row = con.execute(
                            'SELECT * FROM speaker_claim_candidates WHERE candidate_id = ?', (cid,)
                        ).fetchone()
                        if row is None:
                            raise KeyError(f'speaker claim candidate not found: {cid}')
                        if str(row['status'] or '') != 'pending':
                            raise PermissionError(
                                f"cloud profile only resolves pending claims (current status={row['status']!r})"
                            )
                        cand_ref = str(row['speaker_ref'] or '').strip()
                        sug_ref = str(row['suggested_ref'] or '').strip()
                        eff_ref = tref or sug_ref or cand_ref
                        if (
                            cand_ref == 'spk:self'
                            or sug_ref == 'spk:self'
                            or eff_ref == 'spk:self'
                            or _speaker_ref_is_self(con, cand_ref)
                            or _speaker_ref_is_self(con, eff_ref)
                        ):
                            raise PermissionError('cloud profile forbids resolving spk:self claims')
                        if approve:
                            _validate_cloud_display_name(str(row['suggested_name'] or ''))
                        prev_row = con.execute(
                            'SELECT display_name FROM speaker_registry WHERE speaker_ref = ?', (eff_ref,)
                        ).fetchone()
                        before_name = str(prev_row['display_name']) if prev_row is not None else None
                        res = spk_claim.resolve_speaker_claim(
                            con,
                            cid,
                            approve=approve,
                            target_speaker_ref=tref,
                        )
                        aid = _record_cloud_write_audit(
                            con,
                            action_type='cloud_speaker_claim_resolve',
                            target_scope=eff_ref,
                            payload={
                                'candidate_id': cid,
                                'approve': approve,
                                'eff_ref': eff_ref,
                                'suggested_name': str(row['suggested_name'] or ''),
                                'raw_speaker_key': str(row['raw_speaker_key'] or ''),
                                'before_name': before_name,
                            },
                            result=res,
                            reason='cloud_mcp_speaker_claim_resolve',
                        )
                        sanitized = _sanitize_cloud_value({**res, 'before_name': before_name, 'audit_action_id': aid})
                        sanitized.pop('raw_speaker_key', None)
                        return sanitized
                    return spk_claim.resolve_speaker_claim(
                        con,
                        str(args['candidate_id']),
                        approve=args['approve'],
                        target_speaker_ref=args.get('target_speaker_ref'),
                    )
                if name == 'reeng_propose_speaker_claim':
                    blocked = sdb.blocked_scene_ids(con) if is_cloud else frozenset()
                    res = ppl.propose_speaker_claim(
                        con,
                        str(args.get('speaker_ref') or ''),
                        str(args.get('name') or ''),
                        str(args.get('reason') or ''),
                        scene_ids=[str(x) for x in (args.get('scene_ids') or [])][:5],
                        proposed_by='cloud_mcp' if is_cloud else 'local_mcp',
                        exclude_scene_ids=blocked,
                        cloud=is_cloud,
                    )
                    aid = _record_cloud_write_audit(
                        con,
                        action_type='speaker_claim_propose',
                        target_scope=str(res.get('speaker_ref') or args.get('speaker_ref')),
                        payload={k: args.get(k) for k in ('speaker_ref', 'name', 'reason', 'scene_ids')},
                        result={k: res.get(k) for k in ('candidate_id', 'created', 'status', 'suggested_name')},
                        reason='mcp_speaker_claim_propose',
                        requested_by='cloud_mcp' if is_cloud else 'local_mcp',
                    )
                    res = {**res, 'audit_action_id': aid}
                    return _sanitize_cloud_value(res) if is_cloud else res
                if name == 'reeng_review_vocab':
                    return collab.review_vocab_candidate(
                        con,
                        str(args['candidate_id']),
                        action=str(args['action']),
                        canonical_term=args.get('canonical_term'),
                        surface_variant=args.get('surface_variant'),
                    )
                if name == 'reeng_twin_propose_action':
                    return twin.propose_action(
                        con,
                        tier=str(args['tier']),
                        action_type=str(args['action_type']),
                        payload=dict(args.get('payload') or {}),
                        target_scope=str(args.get('target_scope') or ''),
                        reason=str(args.get('reason') or ''),
                        requested_by='mcp',
                    )
                if name == 'reeng_twin_decide_action':
                    return twin.decide_action(
                        con,
                        str(args['action_id']),
                        decision=str(args['decision']),
                        reason=str(args.get('reason') or ''),
                        actor='mcp_user',
                    )
                if name == 'reeng_vault_export':
                    if svault is None:
                        raise RuntimeError('the vault needs numpy')
                    return svault.export_vault(
                        self.db_path,
                        str(args['out_dir']),
                        table_format=str(args.get('table_format') or 'auto'),
                        include_media=args.get('include_media', False),
                        l0_only=args.get('l0_only', False),
                        since_iso=args.get('since_iso'),
                        overwrite=args.get('overwrite', False),
                    )
                if name == 'reeng_recompute_rollback':
                    return sem_recompute.rollback_recompute(con, str(args['run_id']))
            finally:
                con.close()

        con = self._open_ro()
        try:
            is_cloud = self.profile == 'cloud'
            blocked_ids, blocked_ranges = sdb.blocked_scene_info(con) if is_cloud else (frozenset(), [])
            tz_mode = str(args.get('tz') or 'display')
            tz, _, _ = rq.resolve_tz(tz_mode, self.cfg)
            if name == 'reeng_search':
                raw_scope = str(args.get('scope') or ('semantic' if is_cloud else 'all')).lower()
                scope = 'semantic' if is_cloud and raw_scope != 'screen' else raw_scope
                qtext = str(args['query'])
                limit = _opt_int(args.get('limit'), 20)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 20)
                utc_from, utc_to = self._date_bounds(args.get('date_from'), args.get('date_to'), tz)
                if scope == 'semantic':
                    res = sq.query_search_l2(
                        con,
                        qtext,
                        utc_from=utc_from,
                        utc_to=utc_to,
                        limit=limit,
                        exclude_scene_ids=blocked_ids if is_cloud else None,
                        tz_mode=tz_mode,
                        cfg=self.cfg,
                    )
                    if is_cloud:
                        # Tell the caller its audio/all request did not search verbatim speech
                        res['requested_scope'] = raw_scope
                        res['effective_scope'] = scope
                        res['downgraded'] = raw_scope != scope
                        if raw_scope != scope:
                            res['notice'] = (
                                f"cloud profile does not search raw audio transcripts: scope '{raw_scope}' was served "
                                "from L2 semantic summaries, which are model extractions, not verbatim speech. "
                                'Check the original wording with reeng_evidence_context '
                                '(fact_id, or scene_id + utterance_id).'
                            )
                        return _sanitize_cloud_value(res)
                    return res
                if scope == 'screen' and is_cloud:
                    res = rq.query_search_screen(
                        con,
                        qtext,
                        app_name=args.get('app_name'),
                        utc_from=utc_from,
                        utc_to=utc_to,
                        tz_mode=tz_mode,
                        limit=limit,
                        max_chars=1200,
                        exclude_time_ranges=blocked_ranges,
                        cfg=self.cfg,
                    )
                    res.update(requested_scope='screen', effective_scope='screen', downgraded=False)
                    return _sanitize_cloud_value(res)
                res = rq.query_search(
                    con, qtext, utc_from=utc_from, utc_to=utc_to, tz_mode=tz_mode,
                    limit=limit, cfg=self.cfg, scope=scope, app_name=args.get('app_name'),
                )
                if scope == 'all':
                    sem_res = sq.query_search_l2(
                        con, qtext, utc_from=utc_from, utc_to=utc_to, limit=limit, tz_mode=tz_mode, cfg=self.cfg,
                    )
                    res['semantic_count'] = sem_res['count']
                    res['semantic_items'] = sem_res['items']
                return res
            if name == 'reeng_day_scenes':
                hide_media = True if is_cloud else args.get('hide_media_noise', True)
                res = sq.query_day_scenes(
                    con, str(args['date']), hide_media_noise=hide_media,
                    tz_mode=tz_mode, cfg=self.cfg,
                )
                if is_cloud:
                    if blocked_ids:
                        scenes = [
                            s for s in (res.get('scenes') or []) if str(s.get('scene_id') or '') not in blocked_ids
                        ]
                        res['scenes'] = scenes
                        res['count'] = len(scenes)
                    return _sanitize_cloud_value(res)
                return res
            if name == 'reeng_scene_detail':
                inc_utts = False if is_cloud else args.get('include_utterances', True)
                res = sq.query_scene_detail(
                    con, str(args['scene_id']), include_utterances=inc_utts,
                    tz_mode=tz_mode, cfg=self.cfg,
                )
                if is_cloud:
                    if res.get('ok') and str(res.get('scene_id') or '') in blocked_ids:
                        return {
                            'ok': False,
                            'blocked': True,
                            'scene_id': res.get('scene_id'),
                            'error': 'scene_blocked_by_privacy_policy',
                        }
                    return _sanitize_cloud_value(res)
                return res
            if name == 'reeng_commitments_radar':
                limit = _opt_int(args.get('limit'), 50)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 50)
                res = sq.query_commitments_radar(
                    con,
                    direction=str(args.get('direction') or 'all'),
                    status=str(args.get('status') or 'open'),
                    person=args.get('person'),
                    date_from=args.get('date_from'),
                    date_to=args.get('date_to'),
                    include_action_items=args.get('include_action_items', True),
                    limit=limit,
                    exclude_scene_ids=blocked_ids,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_screen_summary':
                return rq.query_screen_summary(con, str(args['date']), tz_mode=tz_mode, cfg=self.cfg)
            if name == 'reeng_screen_ocr':
                sid_raw = args.get('scene_id')
                resolved_sid: str | None = None
                if sid_raw:
                    resolved_sid = sq.resolve_scene_redirect(con, str(sid_raw))
                    if is_cloud and resolved_sid in blocked_ids:
                        return {
                            'ok': False,
                            'blocked': True,
                            'scene_id': resolved_sid,
                            'error': 'scene_blocked_by_privacy_policy',
                        }
                    if not rfts.has_table(con, 'l1_scenes'):
                        raise KeyError(f'scene not found: {resolved_sid}')
                    srow = con.execute(
                        "SELECT start_ms, end_ms FROM l1_scenes WHERE scene_id = ? AND lifecycle != 'tombstoned'",
                        (resolved_sid,),
                    ).fetchone()
                    if srow is None:
                        raise KeyError(f'scene not found: {resolved_sid}')
                    utc_from = int(srow['start_ms'])
                    utc_to = int(srow['end_ms']) + 1
                elif args.get('date') and not args.get('from_iso') and not args.get('to_iso'):
                    d0 = dt.datetime.strptime(str(args['date']).strip(), '%Y-%m-%d').replace(tzinfo=tz)
                    utc_from = int(d0.timestamp() * 1000)
                    utc_to = int((d0 + dt.timedelta(days=1)).timestamp() * 1000)
                else:
                    utc_from, utc_to = self._date_bounds(args.get('from_iso'), args.get('to_iso'), tz)

                if is_cloud:
                    if utc_from is None or utc_to is None:
                        raise ValueError(
                            'cloud profile requires scene_id, date, or both from_iso and to_iso for reeng_screen_ocr'
                        )
                    if utc_to <= utc_from:
                        raise ValueError('to_iso must be later than from_iso')
                    if (utc_to - utc_from) > (_CLOUD_SCREEN_OCR_MAX_WINDOW_MS + 1):
                        raise ValueError('cloud profile limits reeng_screen_ocr time window to 24 hours')
                elif utc_from is not None and utc_to is not None and utc_to <= utc_from:
                    raise ValueError('to_iso must be later than from_iso')

                limit = _opt_int(args.get('limit'), 30)
                max_chars = _opt_int(args.get('max_chars'), 800)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 50)
                    max_chars = _clamp_int(max_chars, 100, 1500)
                else:
                    limit = max(1, limit)
                    max_chars = max(1, max_chars)

                res = rq.query_screen_ocr(
                    con,
                    utc_from=utc_from,
                    utc_to=utc_to,
                    app_name=args.get('app_name'),
                    query=args.get('query'),
                    capture_kind=str(args.get('capture_kind') or 'all'),
                    only_with_text=args.get('only_with_text', True),
                    dedupe=args.get('dedupe', True),
                    max_chars=max_chars,
                    limit=limit,
                    exclude_time_ranges=blocked_ranges if is_cloud else None,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                if resolved_sid is not None:
                    res['scene_id'] = resolved_sid
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_timeline':
                utc_from = rq.parse_iso_ms(str(args['from_iso']), tz)
                utc_to = rq.parse_iso_ms(str(args['to_iso']), tz)
                return rq.query_timeline(
                    con, utc_from, utc_to, tz_mode=tz_mode, limit=_opt_int(args.get('limit'), 200), cfg=self.cfg,
                )
            if name == 'reeng_status':
                def count(table: str) -> int:
                    if not rfts.has_table(con, table):
                        return 0
                    return int(con.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])

                return {
                    'ok': True,
                    'utterances': count('l0_utterances'),
                    'screen_spans': count('l0_screen_spans'),
                    'media': count('media'),
                    'semantic': sq.query_semantic_status(con),
                }
            if name == 'reeng_memory_facts':
                as_of_raw = args.get('as_of')
                as_of_ms = rq.parse_iso_ms(str(as_of_raw), tz) if as_of_raw else None
                limit = _opt_int(args.get('limit'), 50)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 50)
                res = l3.query_memory_facts(
                    con,
                    query=args.get('query'),
                    subject=args.get('subject'),
                    fact_type=args.get('fact_type'),
                    status=str(args.get('status') or 'active'),
                    as_of_ms=as_of_ms,
                    include_history=args.get('include_history', False),
                    limit=limit,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                if is_cloud:
                    return _sanitize_cloud_value(res)
                return res
            if name == 'reeng_pre_meeting_brief':
                days = _opt_int(args.get('days'), 30)
                if is_cloud:
                    days = _clamp_int(days, 1, 90)
                res = collab.generate_pre_meeting_brief(
                    con,
                    person=args.get('person'),
                    project=args.get('project'),
                    days=days,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_daily_report':
                mode = str(args.get('mode') or 'daily').lower()
                if mode == 'morning':
                    res = collab.generate_morning_radar(
                        con,
                        date=args.get('date'),
                        exclude_scene_ids=blocked_ids if is_cloud else None,
                        tz_mode=tz_mode,
                        cfg=self.cfg,
                    )
                    return _sanitize_cloud_value(res) if is_cloud else res
                raw_days = args.get('days')
                eff_days = 7 if (mode == 'weekly' and raw_days is None) else _opt_int(raw_days, 1)
                if is_cloud:
                    eff_days = _clamp_int(eff_days, 1, 14)
                res = collab.generate_daily_report(
                    con,
                    date=args.get('date'),
                    days=eff_days,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    include_screen=not is_cloud,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_export_team_minutes':
                res = collab.export_team_minutes(
                    con,
                    scene_ids=args.get('scene_ids'),
                    date=args.get('date'),
                    fmt=str(args.get('format') or 'markdown'),
                    allow_private_scenes=False if is_cloud else args.get('allow_private_scenes', False),
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_speakers':
                limit = _opt_int(args.get('limit'), 50)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 100)
                res = sq.query_speakers(
                    con,
                    only_unnamed=args.get('only_unnamed', False),
                    query=args.get('query'),
                    limit=limit,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_speaker_claims':
                limit = _opt_int(args.get('limit'), 50)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 50)
                res = spk_claim.query_speaker_claims(
                    con,
                    status=str(args.get('status') or 'pending'),
                    limit=limit,
                )
                if is_cloud:
                    safe_cands: list[dict[str, Any]] = []
                    for c in res.get('candidates') or []:
                        cref = str(c.get('speaker_ref') or '')
                        sref = str(c.get('suggested_ref') or '')
                        if cref == 'spk:self' or sref == 'spk:self' or _speaker_ref_is_self(con, cref):
                            continue
                        item = dict(c)
                        item.pop('raw_speaker_key', None)
                        ev_list = item.get('evidence') or []
                        if isinstance(ev_list, list):
                            # voice-cluster evidence quotes raw L0 text without a scene id: never send it to cloud
                            ev_list = [
                                ({k: v for k, v in ev.items() if k != 'examples'} if isinstance(ev, dict) else ev)
                                for ev in ev_list
                            ]
                            item['evidence'] = ev_list
                        if blocked_ids and isinstance(ev_list, list):
                            item['evidence'] = [
                                sem_score.redact_score(ev, blocked_ids)
                                if isinstance(ev, dict) and ev.get('kind') == 'score' else ev
                                for ev in ev_list
                                if not (isinstance(ev, dict) and str(ev.get('scene_id') or '') in blocked_ids)
                            ]
                            item['score'] = sem_score.redact_score(item.get('score'), blocked_ids)
                        safe_cands.append(item)
                    res['candidates'] = safe_cands
                    res['count'] = len(safe_cands)
                    return _sanitize_cloud_value(res)
                return res
            if name == 'reeng_person_lookup':
                res = ppl.person_lookup(
                    con,
                    str(args.get('name') or ''),
                    recent_days=_clamp_int(_opt_int(args.get('recent_days'), 30), 1, 90),
                    exclude_ranges=blocked_ranges if is_cloud else None,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    cloud=is_cloud,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_speaker_context':
                n_samp = _opt_int(args.get('samples'), 6)
                c_cap = _opt_int(args.get('max_chars_per_sample'), 120)
                if is_cloud:
                    n_samp = _clamp_int(n_samp, 1, 8)
                    c_cap = _clamp_int(c_cap, 40, 120)
                names_arg = args.get('names') or []
                res = ppl.speaker_context(
                    con,
                    str(args.get('speaker_ref') or ''),
                    names=[str(x) for x in names_arg][:5] if isinstance(names_arg, list) else None,
                    samples=n_samp,
                    max_chars=c_cap,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    skip_text=collab._is_personal_complaint if is_cloud else None,
                    cloud=is_cloud,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_scene_speaker_samples':
                k_samp = _opt_int(args.get('samples_per_speaker'), 4)
                c_cap = _opt_int(args.get('max_chars_per_sample'), 120)
                if is_cloud:
                    k_samp = _clamp_int(k_samp, 1, 5)
                    c_cap = _clamp_int(c_cap, 40, 160)
                res = sq.query_scene_speaker_samples(
                    con,
                    str(args['scene_id']),
                    samples_per_speaker=k_samp,
                    max_chars_per_sample=c_cap,
                    max_speakers=10,
                    only_unnamed=args.get('only_unnamed', False),
                    filter_complaints=is_cloud,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                if is_cloud:
                    if res.get('ok') and str(res.get('scene_id') or '') in blocked_ids:
                        return {
                            'ok': False,
                            'blocked': True,
                            'scene_id': res.get('scene_id'),
                            'error': 'scene_blocked_by_privacy_policy',
                        }
                    return _sanitize_cloud_value(res)
                return res
            if name == 'reeng_evidence_context':
                win_s = _opt_int(args.get('window_seconds'), 45)
                c_cap = _opt_int(args.get('max_chars_per_utterance'), 300)
                if is_cloud:
                    win_s = _clamp_int(win_s, 30, 60)
                    c_cap = _clamp_int(c_cap, 40, 300)
                else:
                    win_s = _clamp_int(win_s, 1, 600)
                    c_cap = max(1, c_cap)
                res = sq.query_evidence_context(
                    con,
                    fact_id=args.get('fact_id'),
                    scene_id=args.get('scene_id'),
                    utterance_id=args.get('utterance_id'),
                    window_ms=win_s * 1000,
                    max_chars_per_utterance=c_cap,
                    max_bytes=_CLOUD_EVIDENCE_MAX_BYTES if is_cloud else None,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    filter_complaints=is_cloud,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_proactive_feed':
                limit = _opt_int(args.get('limit'), 20)
                if is_cloud:
                    limit = _clamp_int(limit, 1, 30)
                res = pro.query_proactive_feed(
                    con,
                    trigger_kind=str(args.get('trigger_kind') or 'all'),
                    limit=limit,
                    exclude_scene_ids=blocked_ids,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_context_block':
                budget = _opt_int(args.get('budget_tokens'), 1200)
                if is_cloud and budget > 2000:
                    budget = 2000
                res = ctx_bus.build_context_block(
                    con,
                    query=str(args.get('query') or ''),
                    budget_tokens=budget,
                    app_name=None if is_cloud else args.get('app_name'),
                    scene_id=args.get('scene_id'),
                    include_l0=not is_cloud,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_twin_persona':
                pkey = str(args.get('profile_key') or 'default')
                q_str = str(args.get('query') or '')
                snap = twin.build_three_layer_memory(con, query=q_str, tz_mode=tz_mode, cfg=self.cfg)
                persona = twin.load_persona_profile(con, profile_key=pkey, tz_mode=tz_mode, cfg=self.cfg)
                out: dict[str, Any] = {'ok': True, 'persona': persona, 'memory': snap}
                if args.get('include_audit', True):
                    out['audit'] = twin.query_action_audit(con, limit=20, tz_mode=tz_mode, cfg=self.cfg)
                return out
            if name == 'reeng_twin_draft':
                budget = _opt_int(args.get('budget_tokens'), 900)
                if is_cloud and budget > 1200:
                    budget = 1200
                res = twin.draft_reply_as_twin(
                    con,
                    str(args['prompt']),
                    mode=str(args.get('mode') or 'reply'),
                    audience=str(args.get('audience') or 'internal'),
                    budget_tokens=budget,
                    exclude_scene_ids=blocked_ids if is_cloud else None,
                    include_utterances=not is_cloud,
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
                return _sanitize_cloud_value(res) if is_cloud else res
            if name == 'reeng_vault_verify':
                if svault is None:
                    raise RuntimeError('the vault needs numpy')
                cmp_db = self.db_path if args.get('compare_current_db', True) else None
                return svault.verify_vault(
                    str(args['vault_dir']),
                    db_path=cmp_db,
                    verify_rows=args.get('verify_rows', True),
                )
            if name == 'reeng_recompute_plan':
                overrides = {
                    'llm_model': args.get('llm_model'),
                    'llm_url': args.get('llm_url'),
                }
                return sem_recompute.plan_recompute(
                    con,
                    profile_name=args.get('profile_name'),
                    profile_overrides=overrides,
                    layers=args.get('layers'),
                    dates=args.get('dates'),
                    since_date=args.get('since_date'),
                    force=args.get('force', False),
                    tz_mode=tz_mode,
                    cfg=self.cfg,
                )
            if name == 'reeng_recompute_runs':
                return sem_recompute.list_recompute_runs(con, limit=_opt_int(args.get('limit'), 20))
            raise KeyError(f'unknown tool: {name}')
        finally:
            con.close()

    def _serialize_tool_result(self, res: dict[str, Any], page: int = 1) -> str:
        text = _dumps(res)
        if self.max_result_bytes is None or (page == 1 and len(text.encode('utf-8')) <= self.max_result_bytes):
            return text
        return _dumps(_paginate_result(res, self.max_result_bytes, page))

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return _rpc_error(None, -32600, 'Invalid Request: expected JSON object')
        method = msg.get('method')
        req_id = msg.get('id')
        params = msg.get('params') or {}
        if not isinstance(params, dict):
            params = {}

        # JSON-RPC notifications have no id
        if req_id is None:
            return None

        if method == 'initialize':
            client_ver = str(params.get('protocolVersion') or '').strip()
            neg_ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return _rpc_result(req_id, {
                'protocolVersion': neg_ver,
                'capabilities': {'tools': {}},
                'serverInfo': {**SERVER_INFO, 'profile': self.profile},
            })
        if method == 'ping':
            return _rpc_result(req_id, {})
        if method == 'tools/list':
            return _rpc_result(req_id, {'tools': self.active_tools()})
        if method == 'tools/call':
            tname = str(params.get('name') or '')
            targs = params.get('arguments') or {}
            if not isinstance(targs, dict):
                return _rpc_error(req_id, -32602, 'Invalid params: arguments must be an object')
            known = self.active_tool_names()
            if tname not in known:
                if tname in _WRITE_TOOL_NAMES and not self.allow_write:
                    return _rpc_error(req_id, -32601, f'Method not available in read-only mode: {tname}')
                if self.profile == 'cloud' and tname in {t['name'] for t in _READ_TOOLS}:
                    return _rpc_error(req_id, -32601, f'Tool disabled in cloud profile: {tname}')
                return _rpc_error(req_id, -32601, f'Unknown tool: {tname}')
            try:
                targs = _typed_booleans(tname, targs)
                page = _opt_int(targs.pop('result_page', None), 1)
                res = self._call_tool(tname, targs)
                return _rpc_result(req_id, {
                    'content': [{'type': 'text', 'text': self._serialize_tool_result(res, page)}],
                    'isError': False,
                })
            except Exception as exc:  # noqa: BLE001
                return _rpc_result(
                    req_id,
                    {
                        'content': [
                            {'type': 'text', 'text': json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)}
                        ],
                        'isError': True,
                    },
                )
        return _rpc_error(req_id, -32601, f'Method not found: {method}')

    def handle_payload(self, payload: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Handle a single JSON-RPC object or a JSON-RPC 2.0 batch array."""
        if isinstance(payload, list):
            if not payload:
                return _rpc_error(None, -32600, 'Invalid Request: empty batch')
            responses: list[dict[str, Any]] = []
            for item in payload:
                resp = self.handle_message(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        return self.handle_message(payload)


def serve_stdio(
    db_path: str,
    *,
    allow_write: bool = False,
    profile: str = 'local',
) -> int:
    with contextlib.suppress(AttributeError):
        sys.stdin.reconfigure(encoding='utf-8')
        sys.stdout.reconfigure(encoding='utf-8')
    server = ReEngMCPServer(db_path, allow_write=allow_write, profile=profile)
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError as exc:
            sys.stdout.write(json.dumps(_rpc_error(None, -32700, f'Parse error: {exc}')) + '\n')
            sys.stdout.flush()
            continue
        resp = server.handle_payload(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
            sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog='reeng_mcp.py', description='ReEng MCP Server (stdio or Streamable HTTP)')
    default_root = rq.resolve_data_root()
    ap.add_argument('--db', default=rq.resolve_db_path(default_root))
    ap.add_argument(
        '--profile', choices=VALID_PROFILES, default='local', help='Tool & privacy profile (local or cloud)'
    )
    ap.add_argument('--allow-write', action='store_true', help='Enable write tools (local profile only)')
    ap.add_argument(
        '--allow-cloud-speaker-write', action='store_true',
        help='Enable guarded speaker rename & claim resolution in cloud profile (--transport http only)',
    )
    ap.add_argument('--transport', choices=('stdio', 'http'), default='stdio', help='MCP transport mode')
    ap.add_argument('--host', default='127.0.0.1', help='Bind host for --transport http')
    ap.add_argument('--port', type=int, default=8766, help='Bind port for --transport http')
    ap.add_argument('--token', default=None, help='Static Bearer token for HTTP auth')
    ap.add_argument('--token-env', default='REENG_MCP_TOKEN', help='Env var name holding HTTP Bearer token')
    ap.add_argument('--token-file', default=None, help='Path to secret file (plain text or JSON with token/mcp_token)')
    ap.add_argument('--audit-log', default=None, help='Optional JSONL path for metadata-only MCP call audit')
    ap.add_argument(
        '--rate-limit-rpm', type=int, default=60, help='Max /mcp requests per minute per client (0 disables)'
    )
    ap.add_argument(
        '--write-rate-limit-rpm', type=int, default=10,
        help='Max /mcp write tool calls per minute per client (0 disables)',
    )
    args = ap.parse_args(argv)
    if not os.path.exists(args.db):
        ap.error(f'ReEng database not found: {args.db} (set REENG_DATA to the data directory, or pass --db)')
    if args.profile == 'cloud' and args.allow_write:
        ap.error('--allow-write is forbidden when --profile cloud is selected')
    if args.allow_cloud_speaker_write and args.profile != 'cloud':
        ap.error('--allow-cloud-speaker-write requires --profile cloud')
    if args.allow_cloud_speaker_write and args.transport != 'http':
        # Refused rather than ignored; stdio gets no cloud writes until they go through the approval ledger
        ap.error('--allow-cloud-speaker-write works only with --transport http; stdio serves no cloud writes')
    c_writes = _CLOUD_PERMITTED_WRITE_TOOLS if args.allow_cloud_speaker_write else None
    if args.transport == 'http':
        from gateway import realtime_api as rt_api

        try:
            token = rt_api.load_auth_token(token=args.token, token_env=args.token_env, token_file=args.token_file)
        except (OSError, ValueError) as exc:
            ap.error(f'cannot read --token-file {args.token_file}: {exc}')
        # Every HTTP request must carry the token, also on 127.0.0.1: a tunnel or proxy in front of the port
        # makes loopback requests come from anywhere.
        if not token:
            ap.error(
                '--transport http needs a Bearer token and none is configured. Generate one with\n'
                '  python -c "import secrets; print(secrets.token_hex(32))"\n'
                f'and pass it with {args.token_env}=<token>, --token-file <file holding the token>, or --token '
                '<token>. Clients send it as "Authorization: Bearer <token>". Local agents can use the default '
                'stdio transport, which needs no token.'
            )
        rt_api.serve_realtime(
            args.db,
            host=args.host,
            port=args.port,
            allow_write=args.allow_write,
            auth_token=token,
            mcp_profile=args.profile,
            mcp_only=True,
            mcp_cloud_write_tools=c_writes,
            audit_log_path=args.audit_log,
            rate_limit_rpm=args.rate_limit_rpm,
            write_rate_limit_rpm=args.write_rate_limit_rpm,
        )
        return 0
    return serve_stdio(args.db, allow_write=args.allow_write, profile=args.profile)


if __name__ == '__main__':
    sys.exit(main())
