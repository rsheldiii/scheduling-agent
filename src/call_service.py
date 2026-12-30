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
from .domain import CallBrief, phone_number
from .playbooks import playbooks
from .privacy import disclosure_fields, evidence_cipher, profile_metadata, redact_data
from .review import review
from .secrets import get_secret
from .telemetry import event, failure
from .voices import DEFAULT_VOICE, is_valid_voice
from .scheduling_context import recipient_context as resolve_context, today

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


def incoming_brief() -> CallBrief:
    return CallBrief(goal="Answer the incoming call, establish its purpose and take a message or help with scheduling.",
                     recipient_context=resolve_context(), calendar_hold_minutes=int(os.getenv("CALENDAR_HOLD_MINUTES", "60")))


def prepare_call(kind: str, to: str | None = None) -> dict:
    """Open a request and hand over the playbook. No model is involved, so this is instant and free."""
    if kind not in playbooks():
        raise ValueError(f"Unknown kind of call. Use one of: {', '.join(playbooks())}")
    number = phone_number(to) if to else None
    book = playbooks()[kind]
    row = db.create_call(CallBrief(goal="Not yet planned."), number=number, scenario=kind)
    event("call_prepared", row.id, kind=kind)
    on_file = [f for f in profile_metadata()["available_identity_fields"] if f != "name"]
    return {
        "request_id": row.id,
        "now": today(),
        "they_will_ask": book.they_will_ask,
        "settle_first": book.settle_first,
        "on_file": on_file,
        "usually_shared": [f for f in book.usually_shared if f in on_file],
        "earlier_calls": [{"date": h["date"], "summary": h["summary"]} for h in db.history(number=number, limit=3)] if number else [],
        "next_step": (
            "Go through settle_first one item at a time and fill in what you already know from this conversation, memory, calendar, "
            "contacts or the web. Then ask the owner about every item still open, all in one short message, along with whether "
            "any usually_shared details may be given out. You get one round of questions, so leave nothing for later, but skip "
            "what you know or don't need. Use on_file details by name; never ask for their values. The phone agent gives its own "
            "number if they need a callback, and can see the owner's calendar, so don't ask when they're free, only what they'd prefer. If nothing is missing, don't "
            "ask anything. Then place_call."),
    }


def _check_placement_rate() -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with Session(db._get_engine()) as session:
        rows = session.exec(select(db.CallRecord.id).where(col(db.CallRecord.dialed_at) >= cutoff)).all()
    if len(rows) >= int(os.getenv("RATE_LIMIT_CALLS_PER_HOUR", "30")):
        raise HTTPException(429, "Outgoing call rate limit exceeded")


async def place_call(request_id: str, to: str, brief: CallBrief, share: list[str] | None = None,
                     voice: str | None = None) -> dict:
    """Dial a plan exactly once. The first submission is reviewed, and comes back undialled if a gap would sink the call."""
    number = phone_number(to)
    row = require_call(request_id)
    if row.direction != "outgoing" or row.status != "awaiting_info":
        return snapshot(row)  # Retrying the same request never dials again.
    grants = disclosure_fields(share or [], row.direction)
    voice = (voice or os.getenv("LIVE_VOICE") or DEFAULT_VOICE).lower()
    if not is_valid_voice(voice):
        raise ValueError("Unknown voice; see /voices")
    if not all(config().values()):
        raise ValueError("Twilio credentials, PHONE_NUMBER_FROM and DOMAIN are required")
    if not get_secret("openai_api_key", "OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY is required")
    evidence_cipher(row.id)  # Fail before dialing if evidence cannot be encrypted.
    playbook = playbooks().get(row.scenario) or playbooks()["other"]
    brief = CallBrief.model_validate(redact_data({
        **brief.model_dump(), "approach": playbook.on_the_call,
        "recipient_context": resolve_context(brief.recipient_context).model_dump(),
        "calendar_hold_minutes": int(os.getenv("CALENDAR_HOLD_MINUTES", "60"))}))
    if not db.dialogue(row.id):
        gaps = await review(brief, playbook, share or [])
        event("plan_reviewed", row.id, kind=row.scenario, gaps=len(gaps))
        if gaps:
            # Reviewed once only: whatever comes back next is the owner's final word.
            db.add_turn(row.id, "agent", "; ".join(g.ask for g in gaps))
            return {**snapshot(row), "status": "not_placed", "gaps": [g.model_dump() for g in gaps],
                    "next_step": "Nothing was dialled. Answer these from what you know, or ask the owner in one short message, "
                                 "then call place_call again with the same request_id and the whole plan. It will dial then, "
                                 "even if something is still unknown."}
    async with _placement_lock:
        _check_placement_rate()
        if not db.update_call(row.id, expected=["awaiting_info"], status="dialing", dialed_at=db.now(),
                              brief=brief.model_dump(), counterparty_number=number,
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
        event("call_dialled", row.id, kind=row.scenario)
    except Exception as exc:
        failure("dial", exc, row.id)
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
