"""Deterministic canonical JSON serialization and SHA-256 hashing."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(data: Any) -> bytes:
    """Serialize arbitrary JSON-compatible data deterministically."""
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def canonical_sha256(data: Any) -> str:
    """Return the hex SHA-256 digest of the canonical JSON representation."""
    return hashlib.sha256(canonical_json(data)).hexdigest()
