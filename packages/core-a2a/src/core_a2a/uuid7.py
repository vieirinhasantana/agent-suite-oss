"""RFC 9562 monotonic UUID v7 generator and timestamp extractor."""

from __future__ import annotations

import os
import threading
import time
import uuid

_LOCK = threading.Lock()
_LAST_MS = 0
_LAST_SEQ = 0


def uuid7() -> str:
    """Generate a lexicographically sortable RFC 9562 UUID v7 string."""
    global _LAST_MS, _LAST_SEQ
    with _LOCK:
        ts_ms = time.time_ns() // 1_000_000
        if ts_ms <= _LAST_MS:
            ts_ms = _LAST_MS
            _LAST_SEQ = (_LAST_SEQ + 1) & 0xFFF
            if _LAST_SEQ == 0:
                ts_ms += 1
                _LAST_MS = ts_ms
        else:
            _LAST_MS = ts_ms
            # Clear top bit so 12-bit sequence has headroom within the same ms
            _LAST_SEQ = int.from_bytes(os.urandom(2), "big") & 0x07FF

        seq = _LAST_SEQ

    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    value = (
        ((ts_ms & ((1 << 48) - 1)) << 80)
        | (0x7 << 76)
        | ((seq & 0xFFF) << 64)
        | (0b10 << 62)
        | rand_b
    )
    return str(uuid.UUID(int=value))


def extract_uuid7_timestamp_ms(value: str) -> int:
    """Extract the 48-bit Unix millisecond timestamp from a UUID v7 string."""
    parsed = uuid.UUID(value)
    if parsed.version != 7:
        raise ValueError(f"Expected UUID version 7, got version {parsed.version}")
    return parsed.int >> 80
