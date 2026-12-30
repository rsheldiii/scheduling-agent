"""A bounded caller label from Twilio; never used as identity verification."""
from __future__ import annotations

import re


def _sanitize_caller_name(name: str | None) -> str | None:
    if not name:
        return None
    return re.sub(r"[^\w\s'\-.]", "", name).strip()[:64] or None
