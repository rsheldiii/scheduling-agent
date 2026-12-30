"""Inbound per-number throttle. Outbound limits use durable placement timestamps."""
from __future__ import annotations

import collections
import os
import time

from fastapi import HTTPException

_incoming_call_timestamps: dict[str, collections.deque[float]] = collections.defaultdict(collections.deque)


def _check_incoming_rate_limit(from_number: str) -> None:
    limit = int(os.getenv("RATE_LIMIT_INCOMING_CALLS_PER_HOUR", "10"))
    now = time.monotonic()
    for key in list(_incoming_call_timestamps):
        entries = _incoming_call_timestamps[key]
        while entries and entries[0] < now - 3600:
            entries.popleft()
        if not entries:
            del _incoming_call_timestamps[key]
    timestamps = _incoming_call_timestamps[from_number]
    if len(timestamps) >= limit:
        raise HTTPException(429, "Rate limit exceeded for this caller")
    timestamps.append(now)
