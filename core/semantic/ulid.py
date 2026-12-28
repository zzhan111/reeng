"""ulid.py — monotonic Crockford Base32 ULID generator (zero external dependencies)."""
from __future__ import annotations

import os
import threading
import time

_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
_LOCK = threading.Lock()
_LAST_MS = 0
_LAST_RAND = 0
_MAX_RAND = (1 << 80) - 1


def _encode_base32(value: int, length: int) -> str:
    chars = ['0'] * length
    for i in range(length - 1, -1, -1):
        chars[i] = _ALPHABET[value & 0x1F]
        value >>= 5
    return ''.join(chars)


def new_ulid(prefix: str = '', ts_ms: int | None = None) -> str:
    """Generate a lexicographically sortable 26-char Crockford Base32 ULID, optionally prefixed."""
    global _LAST_MS, _LAST_RAND
    with _LOCK:
        ms = int(time.time() * 1000) if ts_ms is None else max(0, int(ts_ms))
        if ms <= _LAST_MS and ts_ms is None:
            ms = _LAST_MS
            rand = _LAST_RAND + 1
            if rand > _MAX_RAND:
                ms += 1
                rand = int.from_bytes(os.urandom(10), 'big')
        elif ts_ms is not None and ms == _LAST_MS:
            rand = (_LAST_RAND + 1) & _MAX_RAND
        else:
            rand = int.from_bytes(os.urandom(10), 'big')
        if ts_ms is None or ms >= _LAST_MS:
            _LAST_MS = ms
            _LAST_RAND = rand
        raw = (ms << 80) | rand
    return f'{prefix}{_encode_base32(raw, 26)}'
