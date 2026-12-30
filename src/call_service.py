"""Application call lifecycle shared by MCP, HTTP, Twilio and recovery."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from fastapi import HTTPException
from sqlmodel import Session, col, select
from twilio.rest import Client
from twilio.http.http_client import TwilioHttpClient
from twilio.twiml.voice_response import VoiceResponse

from . import persistence as db
from .domain import CallBrief, RecipientContext, phone_number
from .preparation import prepare
from .privacy import disclosure_fields, evidence_cipher, profile_metadata, redact, redact_data
from .secrets import get_secret
from .voices import DEFAULT_VOICE, is_valid_voice
from .scheduling_context import recipient_context as resolve_context

TERMINAL = {"completed", "failed", "needs_reconciliation", "awaiting_info"}
PROVIDER_TERMINAL = {"completed", "busy", "no-answer", "failed", "canceled"}
_placement_lock = asyncio.Lock()


@lru_cache
def config() -> dict[str, str]:
    return {"account": get_secret("twilio_account_sid", "TWILIO_ACCOUNT_SID") or "",
            "token": get_secret("twilio_auth_token", "TWILIO_AUTH_TOKEN") or "",
            "from": get_secret("twilio_phone_from", "PHONE_NUMBER_FROM") or "",
            "domain": os.getenv("DOMAIN", "").removeprefix("https://").removeprefix("http://").rstrip("/")}


def twilio() -> Client:
    cfg = config()
    return Client(cfg["account"], cfg["token"], http_client=TwilioHttpClient(timeout=10, max_retries=0))


def media_twiml(row: db.CallRecord) -> str:
    response = VoiceResponse()
    if row.direction == "incoming":
        response.say("Connecting you to the A. I. assistant.")
    stream = response.connect().stream(url=f"wss://{config()['domain']}/media-stream/{row.id}")
    stream.parameter(name="token", value=row.media_token)
    response.hangup()  # A broken stream must not leave an unattended call open.
    return str(response)


def snapshot(row: db.CallRecord) -> dict:
    return {"request_id": row.id, "status": row.status, "scenario": row.scenario,
            "number": row.counterparty_number, "call_sid": row.call_sid,
            "summary": row.summary, "outcome": row.outcome,
            "calendar_status": row.calendar_status, "error": row.error}


def planning_state(row: db.CallRecord, brief: CallBrief, reply: str = "") -> dict:
    """What the client needs for its next step. Readiness is decided here, not by a model."""
    missing = brief.missing_questions()
    left = max(0, max_turns() - sum(t["role"] == "client" for t in db.dialogue(row.id)))
    if missing:
        step = ("Resolve the open items: look up those with resolver=client using your own tools, and ask the owner "
                "those with resolver=owner. Never invent answers. Then call discuss_call with this request_id, the "
                "answers keyed by item ID, and anything else you learned in message.")
        if not left:
            step = "This request has used its planning turns with required items still open. Start a new request stating everything known."
    else:
        step = ("Ready. Ask the owner which identity_fields_requested may be shared on this call, then place_call "
                "with this request_id and number. To change the plan first, call discuss_call again.")
    return {**snapshot(row), "reply": reply, "ready": not missing, "brief": row.brief,
            "open_items": [q.model_dump() for q in brief.questions if not brief.answers.get(q.id, "").strip()],
            "identity_fields_requested": brief.identity_fields,
            "identity_fields_available": profile_metadata()["available_identity_fields"],
            "turns_remaining": left, "next_step": step}


def max_turns() -> int:
    return int(os.getenv("PLANNING_MAX_TURNS", "8"))


async def discuss_call(message: str, request_id: str | None = None, to: str | None = None,
                       recipient_context: RecipientContext | None = None,
                       answers: dict[str, str] | None = None) -> dict:
    """One turn of pre-call planning. Each turn re-plans from the whole dialogue."""
    answers = answers or {}
    if len(message) > 12000 or any(len(v) > 6000 for v in answers.values()):
        raise ValueError("Message or answer too long")
    if not message.strip() and not (request_id and answers):
        raise ValueError("Provide a message, or answers to open items of an existing request")
    number = phone_number(to) if to else None
    row: db.CallRecord | None = None
    turns: list[dict[str, str]] = []
    if request_id is None:
        context = resolve_context(recipient_context)
        current = CallBrief(goal="Not yet planned.", recipient_context=context,
                            calendar_hold_minutes=int(os.getenv("CALENDAR_HOLD_MINUTES", "60")))
    else:
        row = require_call(request_id)
        if row.direction != "outgoing" or row.status != "awaiting_info":
            return {**snapshot(row), "ready": False, "reply": "This call has already been placed; its plan can no longer change."}
        current = CallBrief.model_validate(row.brief)
        if recipient_context is not None:
            current.recipient_context = resolve_context(recipient_context)
        context = current.recipient_context
        number = number or row.counterparty_number
        if set(answers) - {q.id for q in current.questions}:
            raise ValueError("Answers must use the item IDs returned by discuss_call")
        turns = db.dialogue(row.id)
        if sum(t["role"] == "client" for t in turns) >= max_turns():
            return planning_state(row, current, "Planning turn limit reached; nothing was changed.")
    current.answers.update({k: v for k, v in answers.items() if v.strip()})
    said = message.strip() or "Answers submitted for: " + ", ".join(sorted(answers))
    turns.append({"role": "client", "text": said})
    left = max_turns() - sum(t["role"] == "client" for t in turns)
    # Plan before persisting: a failed model call must not leave a blank request
    # that looks ready to dial, or consume one of the bounded turns.
    result = await prepare(turns, number, context, current if row else None, left)
    # Answers are the owner's words: keep them and the questions they answer even
    # if the planner dropped the question after folding the answer into facts.
    asked = {q.id for q in result.brief.questions}
    kept = [q for q in current.questions if q.id in current.answers and q.id not in asked]
    plan = result.brief.model_dump()
    plan["questions"] = [q.model_dump() for q in kept] + plan["questions"][:30 - len(kept)]
    brief = CallBrief(**plan, answers=current.answers, recipient_context=context,
                      calendar_hold_minutes=current.calendar_hold_minutes)
    async with _placement_lock:  # A concurrent placement sees the old plan or the new one, never a mix.
        if row is None:
            row = db.create_call(brief, number=number, scenario=result.scenario)
        elif not db.update_call(row.id, expected=["awaiting_info"], brief=redact_data(brief.model_dump()),
                                scenario=result.scenario, counterparty_number=number):
            return {**snapshot(require_call(row.id)), "ready": False,
                    "reply": "This call was placed while planning; its plan did not change."}
        db.add_turn(row.id, "client", said)
        db.add_turn(row.id, "agent", result.reply)
    return planning_state(require_call(row.id), brief, redact(result.reply))


def _check_placement_rate() -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with Session(db._get_engine()) as session:
        rows = session.exec(select(db.CallRecord.id).where(col(db.CallRecord.dialed_at) >= cutoff)).all()
    if len(rows) >= int(os.getenv("RATE_LIMIT_CALLS_PER_HOUR", "30")):
        raise HTTPException(429, "Outgoing call rate limit exceeded")


async def place_call(request_id: str, to: str, authorized_identity_fields: list[str] | None = None,
                     voice: str | None = None) -> dict:
    """Deterministic gate: dials only a plan with no open required items, exactly once."""
    number = phone_number(to)
    async with _placement_lock:
        row = db.get_call(request_id)
        if row is None:
            raise ValueError("Unknown request_id")
        if row.status != "awaiting_info":
            return snapshot(row)  # Retrying the same request never dials again.
        if row.counterparty_number and row.counterparty_number != number:
            raise ValueError("Number differs from the planned recipient; discuss_call with the new number first")
        brief = CallBrief.model_validate(row.brief)
        if "recipient_context" not in row.brief:
            brief.recipient_context = resolve_context()
        if "calendar_hold_minutes" not in row.brief:
            brief.calendar_hold_minutes = int(os.getenv("CALENDAR_HOLD_MINUTES", "60"))
        brief = CallBrief.model_validate(brief.model_dump())
        if brief.missing_questions():
            return planning_state(row, brief, "Not placed: required items are still open.")
        grants = disclosure_fields(authorized_identity_fields or [], row.direction)
        voice = (voice or os.getenv("LIVE_VOICE") or DEFAULT_VOICE).lower()
        if not is_valid_voice(voice):
            raise ValueError("Unknown voice; see /voices")
        if not all(config().values()):
            raise ValueError("Twilio credentials, PHONE_NUMBER_FROM and DOMAIN are required")
        if not get_secret("openai_api_key", "OPENAI_API_KEY"):
            raise ValueError("OPENAI_API_KEY is required")
        evidence_cipher(row.id)  # Fail before dialing if evidence cannot be encrypted.
        _check_placement_rate()
        if not db.update_call(row.id, expected=["awaiting_info"], status="dialing", dialed_at=db.now(),
                              brief=redact_data(brief.model_dump()), counterparty_number=number,
                              authorized_identity_fields=grants, voice=voice):
            return snapshot(require_call(row.id))
    row = require_call(row.id)
    try:
        # No automatic retries on an ambiguous POST. Persist before crossing this boundary.
        call = await asyncio.to_thread(twilio().calls.create, to=number, from_=config()["from"],
            twiml=media_twiml(row), timeout=30,
            status_callback=f"https://{config()['domain']}/call-status/{row.id}",
            status_callback_event=["initiated", "ringing", "answered", "completed"],
            status_callback_method="POST")
        # A signed callback may already have bound the SID or even ended the call.
        bind_sid(row.id, call.sid)
        db.update_call(row.id, expected=["dialing"], status="ringing")
    except Exception:
        db.update_call(row.id, expected=["dialing", "ringing"], status="needs_reconciliation",
                       error="Dial result uncertain. Check Twilio before preparing another call.")
    return snapshot(require_call(row.id))


def require_call(call_id: str) -> db.CallRecord:
    row = db.get_call(call_id)
    if row is None:
        raise ValueError("Unknown call")
    return row


def bind_sid(call_id: str, sid: str) -> None:
    from sqlalchemy import update
    with Session(db._get_engine()) as session:
        stmt = update(db.CallRecord).where(col(db.CallRecord.id) == call_id, col(db.CallRecord.call_sid).is_(None))
        session.execute(stmt.values(call_sid=sid))
        session.commit()
    if require_call(call_id).call_sid != sid:
        raise ValueError("Call SID mismatch")


def provider_status(call_id: str, sid: str, status: str) -> None:
    row = require_call(call_id)
    if row.direction != "outgoing" or row.status == "awaiting_info":
        raise ValueError("Unexpected provider callback")
    bind_sid(call_id, sid)
    if status in PROVIDER_TERMINAL:
        row = require_call(call_id)
        if row.status in {"completed", "failed", "finalizing"}:
            return
        # A running media handler owns evidence until its finally block.
        values = {"end_reason": status, "ended_at": db.now()}
        if not row.media_started or row.media_ended:
            values["status"] = "finalizing"
        db.update_call(call_id, expected=["dialing", "ringing", "live", "needs_reconciliation"], **values)
    elif status in {"queued", "initiated", "ringing", "in-progress"}:
        db.update_call(call_id, expected=["dialing", "needs_reconciliation"], status="ringing", error=None)


async def hangup(call_sid: str | None) -> None:
    if call_sid:
        await asyncio.to_thread(twilio().calls(call_sid).update, status="completed")
