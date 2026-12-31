from unittest.mock import AsyncMock, MagicMock
from datetime import datetime

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from src import finalization as f
from src.domain import CallBrief, CallOutcome, CalendarEntry
from src.privacy import encrypt_evidence
from src.tools import google_calendar as calendar


@pytest.fixture(autouse=True)
def isolated(isolated_calls):
    pass


def outcome(evidence="f1"):
    return CallOutcome(result="confirmed", summary="Confirmed an appointment at 2 PM.", calendar_event=CalendarEntry(
        title="Appointment", start=datetime.fromisoformat("2026-10-01T14:00:00-04:00"),
        end=datetime.fromisoformat("2026-10-01T14:30:00-04:00"), evidence_ids=[evidence]))


def ended(db):
    row = db.create_call(CallBrief(goal="Book"))
    db.update_call(row.id, status="finalizing", dialed_at="2026-09-20T15:00:00+00:00", evidence=encrypt_evidence(row.id, [
        {"id": "f1", "speaker": "user", "text": "Confirmed October 1 at 2 PM eastern for 30 minutes.", "start_ms": 0, "end_ms": 3000}]))
    return db.get_call(row.id)


async def test_calendar_retry_reuses_saved_outcome(isolated_calls, monkeypatch):
    row = ended(isolated_calls)
    extract = AsyncMock(return_value=outcome())
    monkeypatch.setattr(f, "extract", extract)
    monkeypatch.setattr(calendar, "enabled", lambda: True)
    create = MagicMock(side_effect=[TimeoutError(), "stable-event-id"])
    monkeypatch.setattr(calendar, "create_event", create)
    with pytest.raises(TimeoutError):
        await f.finalize(row)
    saved = isolated_calls.get_call(row.id)
    assert saved.summary and saved.calendar_status == "pending" and saved.outcome
    await f.finalize(saved)
    extract.assert_awaited_once()
    assert create.call_args_list[0] == create.call_args_list[1]
    assert isolated_calls.get_call(row.id).calendar_status == "created"
    assert isolated_calls.get_call(row.id).status == "completed"


async def test_invalid_confirmation_evidence_cannot_write(isolated_calls, monkeypatch):
    monkeypatch.setattr(f, "extract", AsyncMock(return_value=outcome("invented")))
    create = MagicMock()
    monkeypatch.setattr(calendar, "create_event", create)
    with pytest.raises(ValueError, match="references"):
        await f.finalize(ended(isolated_calls))
    create.assert_not_called()


async def test_calendar_disabled_reported_separately(isolated_calls, monkeypatch):
    row = ended(isolated_calls)
    monkeypatch.setattr(f, "extract", AsyncMock(return_value=outcome()))
    monkeypatch.setattr(calendar, "enabled", lambda: False)
    await f.finalize(row)
    saved = isolated_calls.get_call(row.id)
    assert saved.status == "completed" and saved.calendar_status == "disabled"


async def test_estimated_calendar_hold_is_labeled_and_normalized(isolated_calls, monkeypatch):
    row = ended(isolated_calls)
    row.brief["calendar_hold_minutes"] = 45
    entry = outcome()
    entry.calendar_event.end_is_estimated = True
    monkeypatch.setattr(f, "extract", AsyncMock(return_value=entry))
    monkeypatch.setattr(calendar, "enabled", lambda: True)
    create = MagicMock(return_value="event-1")
    monkeypatch.setattr(calendar, "create_event", create)
    await f.finalize(row)
    saved = isolated_calls.get_call(row.id)
    assert saved.outcome["calendar_event"]["end"] == "2026-10-01T14:45:00-04:00"
    assert "actual duration was not specified" in create.call_args.args[1].notes
    assert saved.calendar_status == "created"


async def test_appointment_dated_before_the_call_is_never_written(isolated_calls, monkeypatch):
    row = ended(isolated_calls)
    isolated_calls.update_call(row.id, dialed_at="2026-12-31T03:09:00+00:00")  # "October 1" now means next year.
    extract = AsyncMock(return_value=outcome())
    monkeypatch.setattr(f, "extract", extract)
    with pytest.raises(ValueError, match="before the call"):
        await f.finalize(isolated_calls.get_call(row.id))
    assert isolated_calls.get_call(row.id).outcome is None
    assert extract.call_args.args[2]["call_date"].startswith(("Wednesday December 30, 2026", "Thursday December 31, 2026"))


async def test_exhausted_retries_surface_reconciliation(isolated_calls, monkeypatch):
    row = ended(isolated_calls)
    isolated_calls.update_call(row.id, attempts=4)
    monkeypatch.setattr(f, "extract", AsyncMock(side_effect=RuntimeError("private error body")))
    await f.finalize_pending()
    saved = isolated_calls.get_call(row.id)
    assert saved.status == "needs_reconciliation" and "private error body" not in saved.error


def test_calendar_idempotence_checks_ownership(monkeypatch):
    events = MagicMock()
    events.insert.return_value.execute.side_effect = HttpError(Response({"status": "409"}), b"conflict")
    events.get.return_value.execute.return_value = {"extendedProperties": {"private": {"scheduling_call_id": "call-1"}}}
    service = MagicMock()
    service.events.return_value = events
    monkeypatch.setattr(calendar, "_get_service", lambda: service)
    assert calendar.create_event("call-1", outcome().calendar_event) == calendar.event_id("call-1")
    events.get.return_value.execute.return_value = {"status": "cancelled"}
    with pytest.raises(ValueError, match="conflict"):
        calendar.create_event("call-1", outcome().calendar_event)


def test_calendar_errors_are_not_free_time(monkeypatch):
    monkeypatch.setattr(calendar, "enabled", lambda: False)
    entry = outcome().calendar_event
    assert calendar.check_availability(entry.start, entry.end)["status"] == "unavailable"
    monkeypatch.setattr(calendar, "enabled", lambda: True)
    service = MagicMock()
    service.freebusy.return_value.query.return_value.execute.return_value = {"calendars": {"primary": {"errors": [{"reason": "notFound"}]}}}
    monkeypatch.setattr(calendar, "_get_service", lambda: service)
    assert calendar.check_availability(entry.start, entry.end)["status"] == "unavailable"


@pytest.mark.parametrize("changes", [{"start": "2026-10-01T14:00:00"}, {"end": "2026-10-01T13:00:00-04:00"}])
def test_invalid_calendar_times_rejected(changes):
    data = outcome().calendar_event.model_dump()
    data.update(changes)
    with pytest.raises(ValueError):
        CalendarEntry.model_validate(data)
