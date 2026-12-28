"""llm_client.py — local Inkling-2-Mini (llama-server :8080) OpenAI-compatible client.

Enforces Phase 0 B2 empirical findings:
- Inkling-2-Mini is a reasoning model that outputs reasoning_content before JSON content;
  L2 calls must use max_tokens >= 4096 (Stage 1B >= 2048) to avoid empty content truncation.
- Uses strict json_schema response_format and a consecutive-failure circuit breaker.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_LLM_URL = 'http://127.0.0.1:8080/v1/chat/completions'
DEFAULT_LLM_MODEL = 'inkling-2-mini'
DEFAULT_API_KEY_FILES = (
    os.path.expanduser('~/.config/reeng/llm_api_key'),
    os.path.expanduser('~/.config/recall/llm_api_key'),
)


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    """The server's own reason (e.g. "request (29158 tokens) exceeds the available context size"), if it gave one."""
    try:
        body = exc.read(4096).decode('utf-8', 'replace').strip()
    except (OSError, ValueError):
        return ''
    try:
        err = json.loads(body).get('error')
        body = str(err.get('message') if isinstance(err, dict) else err or body)
    except (ValueError, AttributeError):
        pass
    return f' - {body[:240]}' if body else ''


_CODE_FENCE_RE = re.compile(r'^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$', re.I)

_STAGE1B_BOUNDARY_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'schema_version': {'type': 'string', 'enum': ['l1_1b.v1']},
        'task': {'type': 'string', 'enum': ['boundary_judge']},
        'decision': {'type': 'string', 'enum': ['split', 'keep']},
        'confidence_grade': {'type': 'string', 'enum': ['high', 'medium', 'low']},
        'reason_code': {'type': 'string'},
        'brief_note': {'type': 'string'},
    },
    'required': ['schema_version', 'task', 'decision', 'confidence_grade', 'reason_code', 'brief_note'],
}

_STAGE1B_LONG_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'schema_version': {'type': 'string', 'enum': ['l1_1b.v1']},
        'task': {'type': 'string', 'enum': ['long_scene_scan']},
        'decision': {'type': 'string', 'enum': ['split', 'keep']},
        'split_after_idx': {'type': ['integer', 'null']},
        'confidence_grade': {'type': 'string', 'enum': ['high', 'medium', 'low']},
        'brief_note': {'type': 'string'},
    },
    'required': ['schema_version', 'task', 'decision', 'split_after_idx', 'confidence_grade', 'brief_note'],
}

_STAGE1B_TYPE_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'schema_version': {'type': 'string', 'enum': ['l1_1b.v1']},
        'task': {'type': 'string', 'enum': ['type_disambiguate']},
        'scene_type': {
            'type': 'string',
            'enum': [
                'meeting', 'call', 'in_person_chat', 'solo_memo', 'media_consumption', 'ambient_noise',
                'mixed_uncertain',
            ],
        },
        'confidence_grade': {'type': 'string', 'enum': ['high', 'medium', 'low']},
        'brief_note': {'type': 'string'},
    },
    'required': ['schema_version', 'task', 'scene_type', 'confidence_grade', 'brief_note'],
}


class LLMRequestError(RuntimeError):
    """Raised when a local LLM call fails or returns invalid structured output."""


class CircuitBreakerOpen(LLMRequestError):
    """Raised when the circuit breaker is open due to consecutive failures."""


def resolve_llm_api_key(cfg: dict[str, Any] | None = None) -> str | None:
    cfg = cfg or {}
    if cfg.get('llm_api_key'):
        return str(cfg['llm_api_key']).strip()
    env_key = os.environ.get('REENG_LLM_API_KEY') or os.environ.get('RECALL_LLM_API_KEY')
    if env_key and env_key.strip():
        return env_key.strip()
    candidates = []
    if cfg.get('llm_api_key_file'):
        candidates.append(str(cfg['llm_api_key_file']))
    if os.environ.get('REENG_LLM_API_KEY_FILE'):
        candidates.append(os.environ['REENG_LLM_API_KEY_FILE'])
    candidates.extend(DEFAULT_API_KEY_FILES)
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, encoding='utf-8') as f:
                    val = f.read().strip()
                if val:
                    return val
            except OSError:
                continue
    return None


def _parse_json_content(raw: str) -> dict[str, Any]:
    s = (raw or '').strip()
    if not s:
        raise LLMRequestError('empty LLM response content (check max_tokens >= 4096)')
    m = _CODE_FENCE_RE.match(s)
    if m:
        s = m.group(1).strip()
    try:
        parsed = json.loads(s)
    except ValueError as exc:
        # Attempt recovery if model emitted trailing text around JSON object
        first = s.find('{')
        last = s.rfind('}')
        if first != -1 and last > first:
            try:
                parsed = json.loads(s[first : last + 1])
            except ValueError as exc2:
                raise LLMRequestError(f'invalid JSON content from LLM: {exc2}') from exc2
        else:
            raise LLMRequestError(f'invalid JSON content from LLM: {exc}') from exc
    if not isinstance(parsed, dict):
        raise LLMRequestError('LLM JSON root must be an object')
    return parsed


class InklingClient:
    """OpenAI-compatible client for WIN Inkling-2-Mini with strict JSON Schema & breaker."""

    def __init__(
        self,
        *,
        url: str | None = None,
        model: str | None = None,
        backend_tag: str | None = None,
        api_key: str | None = None,
        cfg: dict[str, Any] | None = None,
        timeout_sec: float = 240.0,
        stage1b_timeout_sec: float = 30.0,
        max_failures: int = 3,
        cooldown_sec: float = 300.0,
        reasoning_effort: str | None = None,
        chat_template_kwargs: dict[str, Any] | None = None,
    ) -> None:
        cfg = cfg or {}
        self.url = str(url or cfg.get('llm_url') or DEFAULT_LLM_URL)
        self.model = str(model or cfg.get('llm_model') or DEFAULT_LLM_MODEL)
        self.model_tag = self.model
        self.backend_tag = str(backend_tag or cfg.get('llm_backend_tag') or 'llama.cpp-win-cuda')
        self.api_key = api_key if api_key is not None else resolve_llm_api_key(cfg)
        self.timeout_sec = float(timeout_sec)
        self.stage1b_timeout_sec = float(stage1b_timeout_sec)
        self.max_failures = int(max_failures)
        self.cooldown_sec = float(cooldown_sec)
        raw_eff = (
            reasoning_effort
            if reasoning_effort is not None
            else (
                cfg.get('llm_reasoning_effort')
                or os.environ.get('REENG_LLM_REASONING_EFFORT')
                or os.environ.get('RECALL_LLM_REASONING_EFFORT')
                or 'low'
            )
        )
        self.reasoning_effort = str(raw_eff).strip() if raw_eff else None
        raw_ctk = chat_template_kwargs if chat_template_kwargs is not None else cfg.get('llm_chat_template_kwargs')
        self.chat_template_kwargs: dict[str, Any] | None = dict(raw_ctk) if isinstance(raw_ctk, dict) else None
        self._consecutive_failures = 0
        self._open_until = 0.0

    def is_breaker_open(self) -> bool:
        return time.monotonic() < self._open_until

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._open_until = 0.0

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.max_failures:
            self._open_until = time.monotonic() + self.cooldown_sec

    def extract_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema_name: str,
        json_schema: dict[str, Any],
        max_tokens: int = 8192,
        temperature: float = 0.1,
        timeout_sec: float | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        if self.is_breaker_open():
            raise CircuitBreakerOpen('Inkling circuit breaker open')

        payload: dict[str, Any] = {
            'model': self.model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
            'temperature': temperature,
            'max_tokens': int(max_tokens),
            'response_format': {
                'type': 'json_schema',
                'json_schema': {
                    'name': schema_name,
                    'strict': True,
                    'schema': json_schema,
                },
            },
        }
        eff = reasoning_effort if reasoning_effort is not None else self.reasoning_effort
        ctk = dict(self.chat_template_kwargs) if self.chat_template_kwargs else {}
        if eff and str(eff).lower() != 'default':
            payload['reasoning_effort'] = str(eff)
            if 'inkling' in self.model.lower() and 'reasoning_effort' not in ctk:
                ctk['reasoning_effort'] = str(eff)
        if ctk:
            payload['chat_template_kwargs'] = ctk
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = 'Bearer ' + self.api_key

        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(
                self.url,
                data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers=headers,
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=timeout_sec or self.timeout_sec) as resp:
                body = json.loads(resp.read().decode('utf-8', 'replace'))
            choice = (body.get('choices') or [{}])[0]
            msg = choice.get('message') or {}
            finish_reason = choice.get('finish_reason')
            try:
                parsed = _parse_json_content(msg.get('content') or '')
            except LLMRequestError as exc:
                if finish_reason == 'length':
                    raise LLMRequestError(f'{exc} [finish_reason=length, max_tokens={max_tokens}]') from exc
                raise
            self._record_success()
            return {
                'data': parsed,
                'usage': body.get('usage') or {},
                'timings': body.get('timings') or {},
                'elapsed_ms': int(round((time.perf_counter() - t0) * 1000)),
                'model_id': str(body.get('model') or self.model),
                'backend_tag': self.backend_tag,
            }
        except urllib.error.HTTPError as exc:
            self._record_failure()
            raise LLMRequestError(f'Inkling request failed: {exc}{_http_error_detail(exc)}') from exc
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, LLMRequestError) as exc:
            self._record_failure()
            raise LLMRequestError(f'Inkling request failed: {exc}') from exc

    # --- Stage 1BClient protocol methods ---

    def judge_boundary(self, req: dict[str, Any]) -> dict[str, Any]:
        res = self.extract_json(
            system_prompt=(
                '你是对话场景边界判定器。根据前后对话和窗口变化，判断是否为同一场会话还是应当切分。'
                '严格按 JSON Schema 输出。'
            ),
            user_prompt=json.dumps(req, ensure_ascii=False),
            schema_name='stage1b_boundary',
            json_schema=_STAGE1B_BOUNDARY_SCHEMA,
            max_tokens=2048,
            temperature=0.0,
            timeout_sec=self.stage1b_timeout_sec,
        )
        return res['data']

    def scan_long_scene(self, req: dict[str, Any]) -> dict[str, Any]:
        res = self.extract_json(
            system_prompt=(
                '你是背靠背会议切分器。判断这段长会议中间是否存在无缝切换的下一场会议切点；无则 keep。'
                '严格按 JSON Schema 输出。'
            ),
            user_prompt=json.dumps(req, ensure_ascii=False),
            schema_name='stage1b_long_scan',
            json_schema=_STAGE1B_LONG_SCHEMA,
            max_tokens=2048,
            temperature=0.0,
            timeout_sec=self.stage1b_timeout_sec,
        )
        return res['data']

    def disambiguate_type(self, req: dict[str, Any]) -> dict[str, Any]:
        res = self.extract_json(
            system_prompt=(
                '你是中文办公音频场景分类器。结合语料判断属于 '
                'meeting/call/in_person_chat/solo_memo/media_consumption/ambient_noise/mixed_uncertain 哪一类。'
            ),
            user_prompt=json.dumps(req, ensure_ascii=False),
            schema_name='stage1b_type',
            json_schema=_STAGE1B_TYPE_SCHEMA,
            max_tokens=2048,
            temperature=0.0,
            timeout_sec=self.stage1b_timeout_sec,
        )
        return res['data']


def resolve_model_profile(
    profile_name: str | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a hot-swappable multimodal model profile from config + explicit overrides."""
    cfg = cfg or {}
    profiles = cfg.get('model_profiles') if isinstance(cfg.get('model_profiles'), dict) else {}
    pname = str(profile_name or cfg.get('active_model_profile') or 'default')
    raw_prof = dict(profiles.get(pname) or {}) if isinstance(profiles.get(pname), dict) else {}
    prof = {
        'profile_name': pname,
        'llm_model': str(raw_prof.get('llm_model') or cfg.get('llm_model') or DEFAULT_LLM_MODEL),
        'llm_url': str(raw_prof.get('llm_url') or cfg.get('llm_url') or DEFAULT_LLM_URL),
        'llm_backend_tag': str(raw_prof.get('llm_backend_tag') or cfg.get('llm_backend_tag') or 'llama.cpp-win-cuda'),
        'llm_api_key': raw_prof.get('llm_api_key'),
        'llm_api_key_file': raw_prof.get('llm_api_key_file'),
        'prompt_ver': raw_prof.get('prompt_ver'),
        'policy_ver': raw_prof.get('policy_ver'),
        'l1_rule_ver': raw_prof.get('l1_rule_ver'),
        'distill_ver': raw_prof.get('distill_ver'),
        'asr_model': str(raw_prof.get('asr_model') or cfg.get('asr_model') or 'sensevoice-small'),
        'ocr_engine': str(raw_prof.get('ocr_engine') or cfg.get('ocr_engine') or 'rapidocr_ppocrv5'),
        'diarize_model': str(raw_prof.get('diarize_model') or cfg.get('diarize_model') or 'campplus_zh_cn_16k'),
    }
    if overrides:
        for k, v in overrides.items():
            if v is not None:
                prof[k] = v
    return prof


def build_llm_client(
    profile: dict[str, Any] | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> InklingClient:
    """Build an OpenAI-compatible client for any resolved model profile (local or remote)."""
    merged_cfg = dict(cfg or {})
    if profile:
        if profile.get('llm_api_key_file'):
            merged_cfg['llm_api_key_file'] = profile['llm_api_key_file']
        if profile.get('llm_api_key'):
            merged_cfg['llm_api_key'] = profile['llm_api_key']
    p = profile or {}
    return InklingClient(
        url=p.get('llm_url'),
        model=p.get('llm_model'),
        backend_tag=p.get('llm_backend_tag'),
        api_key=p.get('llm_api_key'),
        cfg=merged_cfg,
    )
