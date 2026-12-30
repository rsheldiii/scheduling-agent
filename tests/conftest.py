"""Shared fixtures and helpers for the test suite."""

from __future__ import annotations

from typing import Any

import pytest


class FakeHistoryItem:
    """Lightweight stand-in for a Realtime API transcript item."""

    def __init__(self, role: str, content: list[Any]):
        self.role = role
        self.content = content


class FakeContentEntry:
    """Stand-in for a content entry with optional transcript/text fields."""

    def __init__(self, transcript: str | None = None, text: str | None = None):
        self.transcript = transcript
        self.text = text


@pytest.fixture()
def isolated_calls(tmp_path, monkeypatch):
    """Never touch the owner's DB, profile or external provider in call tests."""
    import asyncio
    from cryptography.fernet import Fernet
    from src import persistence as db, privacy, call_service, auth
    from src import rate_limit
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("API_BEARER_TOKEN", "test-bearer-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-real")
    monkeypatch.setenv("TWILIO_SIGNATURE_VALIDATION", "false")
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(privacy, "load_public_user_info", lambda: {"name": "Alice", "date_of_birth": "1990-01-02"})
    monkeypatch.setattr(privacy, "load_sensitive_user_info", lambda: {"ssn_last_four": "9876"})
    cipher = Fernet(Fernet.generate_key())
    monkeypatch.setattr(privacy, "evidence_cipher", lambda _: cipher)
    monkeypatch.setattr(call_service, "evidence_cipher", lambda _: cipher)
    monkeypatch.setattr(call_service, "config", lambda: {"account": "ACtest", "token": "test-token", "from": "+15550001111", "domain": "test.example.com"})
    monkeypatch.setattr(call_service, "_placement_lock", asyncio.Lock())
    auth._get_bearer_token.cache_clear()
    rate_limit._incoming_call_timestamps.clear()
    db.init_db()
    yield db
    db._get_engine().dispose()
    auth._get_bearer_token.cache_clear()
