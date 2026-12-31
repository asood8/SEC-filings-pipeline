"""Keyset (cursor) pagination: a cursor encodes the sort key of the last item on a page.

Unlike offsets, cursors stay correct while new filings arrive: a page never repeats or skips rows
because something was inserted in front of it.
"""

import base64
import binascii
import json
from typing import Any

from fastapi import HTTPException

MAX_ID = 2**63 - 1  # a bigint column's largest value


def encode_cursor(*values: Any) -> str:
    raw = json.dumps(list(values), default=str, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, size: int) -> list[Any]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded))
    except (binascii.Error, UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="invalid cursor") from None
    # Every sort key is text or a whole number that fits its column.
    if (
        not isinstance(values, list)
        or len(values) != size
        or not all(
            (type(v) is int and abs(v) <= MAX_ID) or (isinstance(v, str) and _is_text(v))
            for v in values
        )
    ):
        raise HTTPException(status_code=400, detail="invalid cursor")
    return values


def _is_text(value: str) -> bool:
    """Text the database can compare with: no NUL, no half of a surrogate pair."""
    return "\0" not in value and not any("\ud800" <= c <= "\udfff" for c in value)
