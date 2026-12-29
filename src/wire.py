"""The JSON encoding of everything the bot writes to Redis or hashes. Reads use
json.loads directly: only the write side has a byte-level contract."""

import json
from typing import Any


def dumps(value: Any, *, sort_keys: bool = False) -> bytes:
    """Compact UTF-8 JSON. Queue entries are removed by value (LREM), so these
    bytes must not drift between builds: tests/test_wire.py pins them. NaN,
    infinities and lone surrogates raise ValueError instead of storing text a
    JSON parser refuses."""
    return json.dumps(
        value,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=sort_keys,
    ).encode()
