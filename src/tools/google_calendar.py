"""Blocking Google adapter. Only finalization calls the idempotent write."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime
from typing import Any

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from ..domain import CalendarEntry

_local = threading.local()  # Google httplib2 transports are not thread safe.


def enabled() -> bool:
    return bool(os.getenv("GOOGLE_CALENDAR_CREDENTIALS_JSON") or os.getenv("GOOGLE_CALENDAR_CREDENTIALS"))


def _get_service() -> Any:
    if not getattr(_local, "service", None):
        scopes = ["https://www.googleapis.com/auth/calendar"]
        content = os.getenv("GOOGLE_CALENDAR_CREDENTIALS_JSON")
        if content:
            credentials = service_account.Credentials.from_service_account_info(json.loads(content), scopes=scopes)
        else:
            credentials = service_account.Credentials.from_service_account_file(
                os.environ["GOOGLE_CALENDAR_CREDENTIALS"], scopes=scopes)
        _local.service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
    return _local.service


def _get_calendar_id() -> str:
    return os.getenv("GOOGLE_CALENDAR_ID", "primary")


def check_availability(start: datetime, end: datetime) -> dict:
    if start.utcoffset() is None or end.utcoffset() is None or end <= start:
        raise ValueError("Provide a positive interval with timezone offsets")
    if not enabled():
        return {"status": "unavailable", "reason": "Calendar is not configured; do not assume free"}
    result = _get_service().freebusy().query(body={
        "timeMin": start.isoformat(), "timeMax": end.isoformat(),
        "items": [{"id": _get_calendar_id()}],
    }).execute()
    calendar = result.get("calendars", {}).get(_get_calendar_id())
    if calendar is None or calendar.get("errors") or "busy" not in calendar:
        return {"status": "unavailable", "reason": "Calendar did not return availability"}
    # No event names/locations are disclosed to a phone caller.
    return {"status": "ok", "start": start.isoformat(), "end": end.isoformat(), "busy": calendar["busy"]}


def event_id(call_id: str) -> str:
    return "call" + hashlib.sha256(call_id.encode()).hexdigest()


def create_event(call_id: str, entry: CalendarEntry) -> str:
    ident = event_id(call_id)  # Valid base32hex alphabet; stable through ambiguous timeouts.
    body = {"id": ident, "summary": entry.title,
            "start": {"dateTime": entry.start.isoformat()}, "end": {"dateTime": entry.end.isoformat()},
            "location": entry.location, "description": entry.notes,
            "extendedProperties": {"private": {"scheduling_call_id": call_id}}}
    events = _get_service().events()
    try:
        events.insert(calendarId=_get_calendar_id(), body=body, sendUpdates="none").execute()
    except HttpError as exc:
        if exc.resp.status != 409:
            raise
        existing = events.get(calendarId=_get_calendar_id(), eventId=ident).execute()
        if (existing.get("extendedProperties", {}).get("private", {}).get("scheduling_call_id") != call_id
                or existing.get("status") == "cancelled"):
            raise ValueError("Calendar ID conflict requires reconciliation") from None
    return ident
