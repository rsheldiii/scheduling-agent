"""Durable call lifecycle and bounded history retrieval in one SQLite database."""
from __future__ import annotations

import json
import os
import re
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Column, ColumnElement, Engine, inspect, text, update
from sqlmodel import Field, Session, SQLModel, col, create_engine, select

from .domain import CallBrief, Question, incoming_number
from .privacy import redact, redact_data

_engine: Engine | None = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_engine() -> Engine:
    global _engine
    if _engine is None:
        directory = Path(os.getenv("DATA_DIR", str(Path(__file__).parent.parent / "data")))
        directory.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(f"sqlite:///{directory / 'requests.db'}", connect_args={"timeout": 15})
    return _engine


class CallRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    direction: str
    counterparty_number: str | None = Field(default=None, index=True)
    caller_name: str | None = None
    scenario: str = "custom"
    brief: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    authorized_identity_fields: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    voice: str | None = None
    status: str = Field(default="awaiting_info", index=True)
    call_sid: str | None = Field(default=None, unique=True, index=True)
    dialed_at: str | None = None
    live_session_id: str | None = None
    media_token: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    media_started: bool = False
    media_ended: bool = False
    evidence: str | None = None  # encrypted fragments, never raw transcript text
    end_reason: str | None = None
    summary: str | None = None
    outcome: dict | None = Field(default=None, sa_column=Column(JSON))
    calendar_status: str = "not_needed"
    calendar_event_id: str | None = None
    attempts: int = 0
    next_attempt_at: str | None = None
    error: str | None = None
    usage: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)
    ended_at: str | None = None


class PlanningTurn(SQLModel, table=True):
    """Pre-call dialogue with the MCP client. Kept out of the brief so the phone
    agent receives the agreed contract, not the negotiation that produced it."""
    id: int | None = Field(default=None, primary_key=True)
    call_id: str = Field(index=True)
    role: str  # "client" or "agent"
    text: str
    created_at: str = Field(default_factory=now)


def add_turn(call_id: str, role: str, content: str) -> None:
    with Session(_get_engine()) as session:
        session.add(PlanningTurn(call_id=call_id, role=role, text=redact(content)))
        session.commit()


def dialogue(call_id: str) -> list[dict[str, str]]:
    with Session(_get_engine()) as session:
        rows = session.exec(select(PlanningTurn).where(PlanningTurn.call_id == call_id)
                            .order_by(col(PlanningTurn.id)))
        return [{"role": r.role, "text": r.text} for r in rows]


def init_db() -> None:
    engine = _get_engine()
    SQLModel.metadata.create_all(engine)
    # Additive and repeatable: leave the old tables intact, never infer numbers
    # from prose. An interrupted old call requires reconciliation before retry.
    tables = inspect(engine).get_table_names()
    with Session(engine) as session:
        if "request" in tables:
            for old in session.execute(text('SELECT * FROM "request"')).mappings():
                if session.get(CallRecord, old["request_id"]):
                    continue
                pending = old["status"] not in ("completed", "failed", "awaiting_info")
                questions = old.get("questions") or []
                if isinstance(questions, str):
                    questions = json.loads(questions) or []
                brief = CallBrief(goal=old.get("call_instructions") or old["user_prompt"],
                                  questions=[Question(id=f"q{i+1}", text=q) for i, q in enumerate(questions)])
                old_answers = old.get("answers") or {}
                if isinstance(old_answers, str):
                    old_answers = json.loads(old_answers) or {}
                # Old clients used question text as keys. Preserve recognizable
                # answers without guessing how arbitrary labels mapped to gaps.
                brief.answers = {q.id: str(old_answers[q.id] if q.id in old_answers else old_answers[q.text])
                                 for q in brief.questions if q.id in old_answers or q.text in old_answers}
                session.add(CallRecord(
                    id=old["request_id"], direction="outgoing", scenario=old["scenario"],
                    brief=redact_data(brief.model_dump()), call_sid=old["call_sid"],
                    status="needs_reconciliation" if pending else old["status"],
                    summary=redact(old["summary"]) if old["summary"] else None,
                    created_at=old["created_at"], updated_at=old["updated_at"],
                ))
        if "memoryentry" in tables:
            for old in session.execute(text("SELECT * FROM memoryentry")).mappings():
                ident = f"legacy-memory-{old['id']}"
                if not session.get(CallRecord, ident):
                    session.add(CallRecord(id=ident, direction="legacy", status="completed",
                                           summary=redact(old["content"]), created_at=old["created_at"]))
        session.commit()


def create_call(brief: CallBrief, *, direction: str = "outgoing", number: str | None = None,
                scenario: str = "custom", call_sid: str | None = None,
                caller_name: str | None = None) -> CallRecord:
    row = CallRecord(id=str(uuid.uuid4()), direction=direction,
                     counterparty_number=incoming_number(number or ""), scenario=scenario,
                     brief=redact_data(brief.model_dump()), call_sid=call_sid, caller_name=caller_name,
                     status="ringing" if direction == "incoming" else "awaiting_info")
    with Session(_get_engine()) as session:
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
    return row


def get_call(call_id: str) -> CallRecord | None:
    with Session(_get_engine()) as session:
        return session.get(CallRecord, call_id)


def by_sid(call_sid: str) -> CallRecord | None:
    with Session(_get_engine()) as session:
        return session.exec(select(CallRecord).where(CallRecord.call_sid == call_sid)).first()


def update_call(call_id: str, *, expected: list[str] | None = None, **values: Any) -> bool:
    """Compare-and-set prevents duplicate dialing and late status regressions."""
    stmt = update(CallRecord).where(col(CallRecord.id) == call_id)
    if expected is not None:
        stmt = stmt.where(CallRecord.status.in_(expected))  # type: ignore[attr-defined]
    with Session(_get_engine()) as session:
        result = session.execute(stmt.values(**values, updated_at=now()))
        session.commit()
        return bool(result.rowcount)  # type: ignore[attr-defined]


def calls_in(*statuses: str) -> list[CallRecord]:
    with Session(_get_engine()) as session:
        return list(session.exec(select(CallRecord).where(CallRecord.status.in_(statuses))))  # type: ignore[attr-defined]


def recent(limit: int, incoming_only: bool) -> list[CallRecord]:
    stmt = select(CallRecord).where(CallRecord.direction.in_(["incoming"] if incoming_only else ["incoming", "outgoing"]),  # type: ignore[attr-defined]
                                    CallRecord.status != "awaiting_info")
    with Session(_get_engine()) as session:
        return list(session.exec(stmt.order_by(col(CallRecord.created_at).desc()).limit(limit)))


def history(*, number: str | None, query: str = "", limit: int = 5,
            incoming: bool = False, exclude: str | None = None) -> list[dict[str, Any]]:
    """Prefer exact-number matches; unknown callers never share a null bucket.

    A number is a relevance signal, not authentication. Incoming sessions are
    restricted to that number; outgoing calls may explicitly search more broadly.
    """
    number = incoming_number(number or "")
    if incoming and number is None:
        return []
    tokens = list(dict.fromkeys(re.findall(r"\w{3,}", query.lower())))[:12]
    with Session(_get_engine()) as session:
        stmt = select(CallRecord).where(CallRecord.summary.is_not(None))  # type: ignore[union-attr]
        if incoming or not tokens:
            if not number:
                return []
            stmt = stmt.where(CallRecord.counterparty_number == number)
        else:
            from sqlalchemy import or_
            matches: list[ColumnElement[bool]] = [col(CallRecord.summary).ilike(f"%{t}%") for t in tokens]
            if number:
                matches.append(col(CallRecord.counterparty_number) == number)
            stmt = stmt.where(or_(*matches))
        if exclude:
            stmt = stmt.where(CallRecord.id != exclude)
        stmt = stmt.order_by((CallRecord.counterparty_number == number).desc(),  # type: ignore[attr-defined]
                             CallRecord.created_at.desc()).limit(100)  # type: ignore[attr-defined]
        rows = list(session.exec(stmt))
    rows.sort(key=lambda r: (bool(number and r.counterparty_number == number),
                            sum(t in (r.summary or "").lower() for t in tokens), r.created_at), reverse=True)
    return [{"call_id": r.id, "number": r.counterparty_number, "date": r.dialed_at or r.created_at,
             "direction": r.direction, "summary": redact(r.summary or "")[:1600],
             "outcome": (r.outcome or {}).get("result"),
             "calendar_status": r.calendar_status,
             "unresolved": redact_data((r.outcome or {}).get("unresolved", []))}
            for r in rows[:max(1, min(limit, 10))]]
