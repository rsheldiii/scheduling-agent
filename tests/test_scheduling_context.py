import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from src import call_tools, preparation, mcp_server
from src.domain import CallBrief, RecipientContext, Preparation, BriefPlan
from src.scheduling_context import availability_interval, recipient_context


@pytest.mark.parametrize("date,offset", [("2026-09-22T15:00:00", -4), ("2026-12-22T15:00:00", -5)])
def test_iana_timezone_resolves_appointment_date_without_a_spoken_timezone_question(date, offset):
    brief = CallBrief(goal="Schedule", recipient_context=RecipientContext(timezone="America/New_York"))
    start, end = availability_interval(brief, datetime.fromisoformat(date), None)
    assert start.utcoffset() == timedelta(hours=offset)
    assert end - start == timedelta(minutes=60)


@pytest.mark.parametrize("date", ["2026-03-08T02:30:00", "2026-11-01T01:30:00"])
def test_dst_gap_or_ambiguous_clock_time_requires_resolution(date):
    brief = CallBrief(goal="Schedule", recipient_context=RecipientContext(timezone="America/New_York"))
    with pytest.raises(ValueError):
        availability_interval(brief, datetime.fromisoformat(date), None)


def test_no_timezone_guess_without_config_or_recipient_context(monkeypatch):
    monkeypatch.delenv("DEFAULT_TIMEZONE", raising=False)
    assert recipient_context().timezone == ""
    with pytest.raises(ValueError, match="unresolved"):
        availability_interval(CallBrief(goal="Schedule"), datetime(2026, 9, 22, 15), None)


async def test_calendar_tool_uses_planning_hold_and_can_override_recipient_zone(isolated_calls, monkeypatch):
    brief = CallBrief(goal="Schedule", recipient_context=RecipientContext(timezone="America/New_York"), calendar_hold_minutes=45)
    row = isolated_calls.create_call(brief)
    lookup = Mock(return_value={"status": "ok", "busy": []})
    monkeypatch.setattr(call_tools, "check_availability", lookup)
    tool = call_tools.CallTools(row, lambda: None)
    result = await tool.execute("check_availability", json.dumps({"start": "2026-09-22T15:00:00", "timezone": "America/Chicago"}))
    assert result["status"] == "ok" and result["end_is_estimated"]
    start, end = lookup.call_args.args
    assert start.isoformat() == "2026-09-22T15:00:00-05:00"
    assert end - start == timedelta(minutes=45)
    invalid = await tool.execute("check_availability", json.dumps({"start": "2026-09-22T15:00:00", "end": "2026-09-22T14:00:00"}))
    assert invalid["status"] == "error" and lookup.call_count == 1


async def test_recipient_context_passes_through_preparation_and_persistence(isolated_calls, monkeypatch):
    monkeypatch.setenv("DEFAULT_TIMEZONE", "America/New_York")
    monkeypatch.setenv("CALENDAR_HOLD_MINUTES", "45")
    extracted = AsyncMock(return_value=Preparation(scenario="doctor_appointment", brief=BriefPlan(goal="Schedule")))
    monkeypatch.setattr(preparation, "extract", extracted)
    context = RecipientContext(name="Clinic", location="Austin, TX", timezone="America/Chicago", source="Owner-selected branch")
    result = await mcp_server.discuss_call("Schedule my follow-up", to="+15125551234", recipient_context=context)
    saved = isolated_calls.get_call(result["request_id"])
    assert saved.brief["recipient_context"] == context.model_dump()
    assert saved.brief["calendar_hold_minutes"] == 45
    assert extracted.call_args.args[2]["recipient_context"] == context.model_dump()
    fallback = recipient_context()
    assert fallback.timezone == "America/New_York" and "default" in fallback.source
