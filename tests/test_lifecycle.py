from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import call_service as service
from src.domain import CallBrief
from src.review import Gap

PLAN = CallBrief(goal="Book a table for two", facts=["Party of two"])


@pytest.fixture(autouse=True)
def isolated(isolated_calls, monkeypatch):
    monkeypatch.setattr(service, "review", AsyncMock(return_value=[]))


@pytest.fixture
def provider(monkeypatch):
    client = MagicMock()
    client.calls.create.return_value = MagicMock(sid="CA1")
    monkeypatch.setattr(service, "twilio", lambda: client)
    return client


def pending():
    return service.require_call(service.prepare_call("reservation")["request_id"])


async def test_gaps_come_back_once_then_the_next_submission_dials(provider, monkeypatch):
    review = AsyncMock(return_value=[Gap(ask="How many people?", without_it="They can't book it")])
    monkeypatch.setattr(service, "review", review)
    row = pending()
    result = await service.place_call(row.id, "+1 (415) 555-1234", CallBrief(goal="Book a table"))
    assert result["status"] == "not_placed" and result["gaps"][0]["ask"] == "How many people?"
    provider.calls.create.assert_not_called()
    assert service.require_call(row.id).status == "awaiting_info"
    result = await service.place_call(row.id, "+14155551234", PLAN, ["ssn_last_four"])
    assert result["status"] == "ringing" and review.await_count == 1
    saved = service.require_call(row.id)
    assert saved.counterparty_number == "+14155551234" and saved.brief["facts"] == ["Party of two"]
    assert saved.brief["approach"]
    await service.place_call(row.id, "+14155551234", PLAN)
    provider.calls.create.assert_called_once()
    assert saved.authorized_identity_fields == ["name", "ssn_last_four"]
    assert provider.calls.create.call_args.kwargs["status_callback"].endswith(row.id)


async def test_failed_review_dials_nothing_and_can_be_retried(provider, monkeypatch):
    monkeypatch.setattr(service, "review", AsyncMock(side_effect=[TimeoutError("model unavailable"), []]))
    row = pending()
    with pytest.raises(TimeoutError):
        await service.place_call(row.id, "+14155551234", PLAN)
    provider.calls.create.assert_not_called()
    assert (await service.place_call(row.id, "+14155551234", PLAN))["status"] == "ringing"


async def test_concurrent_placements_dial_once(provider):
    import asyncio
    row = pending()
    await asyncio.gather(*(service.place_call(row.id, "+14155551234", PLAN) for _ in range(5)))
    provider.calls.create.assert_called_once()


async def test_callback_before_rest_response_cannot_regress(provider):
    row = pending()
    def early_callback(**kwargs):
        service.provider_status(row.id, "CA1", "no-answer")
        return MagicMock(sid="CA1")
    provider.calls.create.side_effect = early_callback
    result = await service.place_call(row.id, "+14155551234", PLAN)
    assert result["status"] == "finalizing"
    service.provider_status(row.id, "CA1", "ringing")
    assert service.require_call(row.id).status == "finalizing"


async def test_ambiguous_dial_cannot_retry(provider):
    provider.calls.create.side_effect = TimeoutError("provider response lost")
    row = pending()
    result = await service.place_call(row.id, "+14155551234", PLAN)
    assert result["status"] == "needs_reconciliation"
    await service.place_call(row.id, "+14155551234", PLAN)
    provider.calls.create.assert_called_once()


async def test_unknown_kinds_fields_and_numbers_do_not_dial(provider):
    with pytest.raises(ValueError, match="kind"):
        service.prepare_call("invented")
    with pytest.raises(ValueError, match="E.164"):
        await service.place_call(pending().id, "555-1234", PLAN)
    with pytest.raises(ValueError, match="unavailable"):
        await service.place_call(pending().id, "+14155551234", PLAN, ["passport"])
    provider.calls.create.assert_not_called()


async def test_persisted_rate_limit_applies_to_mcp(provider, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_CALLS_PER_HOUR", "1")
    await service.place_call(pending().id, "+14155551234", PLAN)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await service.place_call(pending().id, "+14155551234", PLAN)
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
