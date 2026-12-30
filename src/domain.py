"""Application contracts, independent of models and phone providers."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator


def phone_number(value: str) -> str:
    """Canonicalize international numbers without guessing a country code."""
    compact = re.sub(r"[\s().-]", "", value)
    if not re.fullmatch(r"\+[1-9]\d{1,14}", compact):
        raise ValueError("Phone number must be in E.164 format, including the country code")
    return compact


def incoming_number(value: str) -> str | None:
    try:
        return phone_number(value)
    except ValueError:
        return None


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=6000)


class Question(Contract):
    """Only in plans saved before playbooks; new plans put answers in facts."""
    model_config = ConfigDict(extra="ignore")
    id: str
    text: str


class RecipientContext(Contract):
    """Public logistics supplied by the owner's assistant."""
    name: str = ""
    location: str = ""
    timezone: str = ""
    source: str = ""

    @model_validator(mode="after")
    def valid_timezone(self) -> RecipientContext:
        if self.timezone:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("Use an IANA timezone such as America/New_York") from None
        return self


class CallBrief(Contract):
    model_config = ConfigDict(extra="ignore")  # Older saved plans have more fields.
    goal: str = Field(min_length=1)
    recipient: str = ""
    facts: list[str] = Field(default_factory=list, max_length=30)
    constraints: list[str] = Field(default_factory=list, max_length=20)
    approach: str = ""  # How this kind of call is best handled, from its playbook.
    fallback: str = "Leave open what you can't settle, and find out what would settle it."
    success_criteria: str = "The other party confirms the outcome."
    questions: list[Question] = Field(default_factory=list)
    answers: dict[str, str] = Field(default_factory=dict)
    recipient_context: RecipientContext = Field(default_factory=RecipientContext)
    calendar_hold_minutes: int = Field(default=60, ge=5, le=480)


class TranscriptFragment(Contract):
    id: str
    speaker: Literal["user", "assistant"]
    text: str
    start_ms: int
    end_ms: int


class CalendarEntry(Contract):
    title: str = Field(min_length=1, max_length=300)
    start: datetime
    end: datetime
    location: str = ""
    notes: str = ""
    evidence_ids: list[str] = Field(min_length=1)
    end_is_estimated: bool = False

    @model_validator(mode="after")
    def valid_interval(self) -> CalendarEntry:
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("Calendar times must include timezone offsets")
        if self.end <= self.start:
            raise ValueError("Calendar end must follow start")
        return self


class CallOutcome(Contract):
    result: Literal["confirmed", "unconfirmed", "information", "failed"]
    summary: str = Field(min_length=1)
    unresolved: list[str] = Field(default_factory=list)
    calendar_event: CalendarEntry | None = None

    @model_validator(mode="after")
    def confirmed_event(self) -> CallOutcome:
        if self.calendar_event and self.result != "confirmed":
            raise ValueError("Only a confirmed outcome can produce a calendar entry")
        return self
