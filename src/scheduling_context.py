"""Resolve routine scheduling context without turning it into spoken questions."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .domain import CallBrief, RecipientContext


def recipient_context(supplied: RecipientContext | None = None) -> RecipientContext:
    result = supplied.model_copy() if supplied else RecipientContext()
    if not result.timezone and os.getenv("DEFAULT_TIMEZONE"):
        result.timezone = os.environ["DEFAULT_TIMEZONE"]
        result.source = (result.source + "; " if result.source else "") + "timezone: configured owner default"
    return RecipientContext.model_validate(result.model_dump())


def today(zone: str = "", when: datetime | None = None) -> str:
    """Spelled out in local time: a UTC date is already tomorrow on a US evening."""
    return (when or datetime.now(timezone.utc)).astimezone(ZoneInfo(zone or os.getenv("DEFAULT_TIMEZONE") or "UTC")).strftime("%A %B %-d, %Y, %-I:%M %p %Z")


def local_time(value: datetime, zone: str) -> datetime:
    if value.utcoffset() is not None:
        return value
    if not zone:
        raise ValueError("Timezone is unresolved")
    tz = ZoneInfo(zone)
    first, second = value.replace(tzinfo=tz, fold=0), value.replace(tzinfo=tz, fold=1)
    if first.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != value:
        raise ValueError("Local time does not exist on this date")
    if first.utcoffset() != second.utcoffset():
        raise ValueError("Local time is ambiguous on this date")
    return first


def availability_interval(brief: CallBrief, start: datetime, end: datetime | None,
                          zone: str = "") -> tuple[datetime, datetime]:
    zone = zone or brief.recipient_context.timezone
    resolved_start = local_time(start, zone)
    resolved_end = (local_time(end, zone) if end else
                    (resolved_start.astimezone(timezone.utc) + timedelta(minutes=brief.calendar_hold_minutes)).astimezone(resolved_start.tzinfo))
    if not timedelta(0) < resolved_end.astimezone(timezone.utc) - resolved_start.astimezone(timezone.utc) <= timedelta(days=31):
        raise ValueError("Availability range must be positive and at most 31 days")
    return resolved_start, resolved_end
