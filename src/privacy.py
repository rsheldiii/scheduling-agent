"""Field-level disclosure and encrypted operational evidence."""
from __future__ import annotations

import hashlib
import difflib
import json
import re
from functools import lru_cache
from typing import Any

from cryptography.fernet import Fernet

from .secrets import get_secret
from .domain import TranscriptFragment
from .tools.user_info import _derive_key, load_public_user_info, load_sensitive_user_info


def profile() -> dict[str, str]:
    return {**load_public_user_info(), **load_sensitive_user_info()}


def profile_metadata() -> dict[str, Any]:
    values = profile()
    return {"name": values.get("name", ""), "available_identity_fields": sorted(values)}


def disclosure_fields(requested: list[str], direction: str) -> list[str]:
    # An authenticated owner grants these at placement. Models and scenarios
    # cannot grant permissions. Incoming callbacks never inherit earlier grants.
    if direction != "outgoing":
        return ["name"]
    if any(field not in profile() for field in requested):
        raise ValueError("An authorized identity field is unavailable in the profile")
    return sorted({"name", *requested})


def read_identity(field: str, allowed: list[str], direction: str) -> dict[str, str]:
    if field not in allowed or (direction != "outgoing" and field != "name"):
        return {"status": "not_authorized", "field": field}
    value = profile().get(field)
    if value is None:
        return {"status": "unavailable", "field": field}
    return {"status": "authorized", "field": field, "value": value}


def withheld_digits(keys: str, allowed: list[str]) -> bool:
    """Whether a run of keypad digits would give away a profile value that was not authorized."""
    pressed = re.sub(r"\D", "", keys)
    values = {field: re.sub(r"\D", "", value) for field, value in profile().items() if field not in allowed}
    return any(len(digits) >= 4 and digits in pressed for digits in values.values())


def redact(text: str) -> str:
    """Defense in depth for known values; not a general-purpose PII classifier.

    Raw fragments are encrypted because sensitive values can span fragments.
    """
    private = dict(load_sensitive_user_info())
    public = load_public_user_info()
    # Legacy flat profiles placed every field in the public tier. These known
    # identifiers remain private regardless of their historical classification.
    for field in ("date_of_birth", "ssn", "ssn_last_four"):
        if public.get(field):
            private[field] = public[field]
    words = {"0": "(?:zero|oh)", "1": "one", "2": "two", "3": "three", "4": "four",
             "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine"}
    for value in sorted(private.values(), key=len, reverse=True):
        if not value:
            continue
        text = re.sub(re.escape(value), "[redacted]", text, flags=re.IGNORECASE)
        digits = re.sub(r"\D", "", value)
        if len(digits) >= 4:
            pattern = r"[\s,.-]*".join(re.escape(c) for c in digits)
            text = re.sub(r"(?<!\d)" + pattern + r"(?!\d)", "[redacted]", text)
            spoken = r"[\s,.-]+".join(words[c] for c in digits)
            text = re.sub(r"\b" + spoken + r"\b", "[redacted]", text, flags=re.IGNORECASE)
    return re.sub(r"\b\d{3}-\d{2}-\d{4}\b", "[redacted]", text)


def redact_data(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_data(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_data(v) for k, v in value.items()}
    return value


def safe_fragments(fragments: list[dict]) -> list[dict]:
    """Redact across deltas and overlaps while retaining IDs and timing."""
    result = [TranscriptFragment.model_validate(f).model_dump() for f in fragments]
    for speaker in ("user", "assistant"):
        selected = [f for f in result if f["speaker"] == speaker]
        original = "".join(f["text"] for f in selected)
        cleaned = redact(original)
        if original == cleaned:
            continue
        spans = [(i, j) for op, i, j, _, _ in difflib.SequenceMatcher(None, original, cleaned, autojunk=False).get_opcodes()
                 if op != "equal"]
        position = 0
        for fragment in selected:
            end = position + len(fragment["text"])
            if any(start < end and stop > position for start, stop in spans):
                fragment["text"] = "[redacted fragment]"
            position = end
    return result


@lru_cache(maxsize=128)
def _cipher(secret: str, call_id: str) -> Fernet:
    # Unique call UUIDs provide distinct salts. Password stretching is amortized
    # across evidence updates, using the same PBKDF2 policy as the profile.
    salt = hashlib.sha256(("call-evidence:" + call_id).encode()).digest()[:16]
    return Fernet(_derive_key(secret, salt))


def evidence_cipher(call_id: str) -> Fernet:
    secret = get_secret("user_info_secret", "USER_INFO_SECRET")
    if not secret:
        raise ValueError("USER_INFO_SECRET is required to encrypt call evidence")
    return _cipher(secret, call_id)


def encrypt_evidence(call_id: str, value: Any) -> str:
    return evidence_cipher(call_id).encrypt(json.dumps(value).encode()).decode()


def decrypt_evidence(call_id: str, value: str | None) -> Any:
    return json.loads(evidence_cipher(call_id).decrypt(value.encode())) if value else []
