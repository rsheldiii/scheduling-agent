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
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    text: str = Field(min_length=1)
    required: bool = True
    # "client" items are public or lookup-able facts the MCP client may resolve
    # with its own tools; "owner" items need the human's decision or consent.
    resolver: Literal["owner", "client"] = "owner"
    why: str = ""


class RecipientContext(Contract):
    """Optional public logistics resolved by the owner-facing MCP client."""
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


class BriefPlan(Contract):
    goal: str = Field(min_length=1)
    recipient: str = ""
    facts: list[str] = Field(default_factory=list, max_length=30)
    constraints: list[str] = Field(default_factory=list, max_length=20)
    fallback: str = "Do not invent missing facts or accept terms outside the user's constraints. Report unresolved questions."
    success_criteria: str = "Establish and confirm the outcome with the other party."
    questions: list[Question] = Field(default_factory=list, max_length=30)
    history_call_ids: list[str] = Field(default_factory=list)
    # Profile field NAMES the recipient is likely to require. Never a grant.
    identity_fields: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def unique_questions(self) -> BriefPlan:
        ids = [q.id for q in self.questions]
        if len(ids) != len(set(ids)):
            raise ValueError("Question IDs must be unique")
        return self


class CallBrief(BriefPlan):
    answers: dict[str, str] = Field(default_factory=dict)
    recipient_context: RecipientContext = Field(default_factory=RecipientContext)
    calendar_hold_minutes: int = Field(default=60, ge=5, le=480)

    def missing_questions(self) -> list[Question]:
        return [q for q in self.questions if q.required and not self.answers.get(q.id, "").strip()]


class Preparation(Contract):
    scenario: str
    brief: BriefPlan
    reply: str = ""  # short message to the MCP client about the next step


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
