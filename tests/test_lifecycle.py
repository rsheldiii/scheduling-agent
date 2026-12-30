from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import call_service as service
from src.domain import CallBrief, Question


@pytest.fixture(autouse=True)
def isolated(isolated_calls):
    pass


@pytest.fixture
def provider(monkeypatch):
    client = MagicMock()
    client.calls.create.return_value = MagicMock(sid="CA1")
    monkeypatch.setattr(service, "twilio", lambda: client)
    return client


def pending(answered=True):
    return service.db.create_call(CallBrief(goal="Book a table", questions=[Question(id="party_size", text="How many?")],
                                            answers={"party_size": "two"} if answered else {}))


async def test_open_items_block_then_deduplicated_placement(provider):
    row = pending(answered=False)
    result = await service.place_call(row.id, "+1 (415) 555-1234")
    assert result["open_items"][0]["id"] == "party_size" and not result["ready"]
    provider.calls.create.assert_not_called()
    assert service.require_call(row.id).status == "awaiting_info"
    row = pending()
    result = await service.place_call(row.id, "+14155551234", ["ssn_last_four"])
    assert result["status"] == "ringing"
    assert service.require_call(row.id).counterparty_number == "+14155551234"
    await service.place_call(row.id, "+14155551234")
    provider.calls.create.assert_called_once()
    assert service.require_call(row.id).authorized_identity_fields == ["name", "ssn_last_four"]
    assert provider.calls.create.call_args.kwargs["status_callback"].endswith(row.id)


async def test_concurrent_placements_dial_once(provider):
    import asyncio
    row = pending()
    await asyncio.gather(*(service.place_call(row.id, "+14155551234") for _ in range(5)))
    provider.calls.create.assert_called_once()


async def test_callback_before_rest_response_cannot_regress(provider):
    row = pending()
    def early_callback(**kwargs):
        service.provider_status(row.id, "CA1", "no-answer")
        return MagicMock(sid="CA1")
    provider.calls.create.side_effect = early_callback
    result = await service.place_call(row.id, "+14155551234")
    assert result["status"] == "finalizing"
    service.provider_status(row.id, "CA1", "ringing")
    assert service.require_call(row.id).status == "finalizing"


async def test_ambiguous_dial_cannot_retry(provider):
    provider.calls.create.side_effect = TimeoutError("provider response lost")
    row = pending()
    result = await service.place_call(row.id, "+14155551234")
    assert result["status"] == "needs_reconciliation"
    await service.place_call(row.id, "+14155551234")
    provider.calls.create.assert_called_once()


async def test_wrong_answer_ids_and_number_changes_do_not_dial(provider):
    row = service.db.create_call(CallBrief(goal="Call hospital"), number="+14155551234")
    with pytest.raises(ValueError, match="Number differs"):
        await service.place_call(row.id, "+14155559999")
    with pytest.raises(ValueError, match="item IDs"):
        await service.discuss_call("More detail", row.id, answers={"invented": "yes"})
    provider.calls.create.assert_not_called()


async def test_persisted_rate_limit_applies_to_mcp(provider, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_CALLS_PER_HOUR", "1")
    await service.place_call(pending().id, "+14155551234")
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await service.place_call(pending().id, "+14155551234")
    assert exc.value.status_code == 429


async def test_restart_reconciles_connected_call(provider, monkeypatch):
    from src import finalization
    row = pending()
    service.db.update_call(row.id, status="live", call_sid="CA1", media_started=True)
    provider.calls.return_value.fetch.return_value = MagicMock(status="in-progress")
    monkeypatch.setattr(finalization, "twilio", lambda: provider)
    end = AsyncMock()
    monkeypatch.setattr(finalization, "hangup", end)
    await finalization.recover_calls(startup=True)
    end.assert_awaited_once_with("CA1")
    assert service.require_call(row.id).status == "finalizing"


async def test_no_answer_finalizes_without_model(provider, monkeypatch):
    from src import finalization
    row = pending()
    service.db.update_call(row.id, status="ringing", call_sid="CA1")
    service.provider_status(row.id, "CA1", "no-answer")
    extract = AsyncMock()
    monkeypatch.setattr(finalization, "extract", extract)
    await finalization.finalize_pending()
    result = service.require_call(row.id)
    assert result.status == "failed"
    assert "no-answer" in result.summary
    extract.assert_not_called()
