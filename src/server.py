"""HTTP/Twilio adapters. All call state belongs to the application database."""
from __future__ import annotations

import asyncio
import os
import secrets

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, field_validator
from sqlalchemy.exc import IntegrityError
from twilio.request_validator import RequestValidator

from . import persistence as db
from .call_service import config, media_twiml, place_call, require_call, provider_status
from .domain import CallBrief, incoming_number, phone_number
from .live import LiveCall
from .preparation import scenarios
from .privacy import evidence_cipher
from .rate_limit import _check_incoming_rate_limit
from .auth import _validate_bearer_token
from .caller_id import _sanitize_caller_name
from .voices import is_valid_voice, list_voices
from .scheduling_context import recipient_context

app = FastAPI()


def _get_config() -> dict[str, str]:
    return {"twilio_auth_token": config()["token"], "domain": config()["domain"]}


async def _validate_twilio_signature(request: Request) -> None:
    if os.getenv("TWILIO_SIGNATURE_VALIDATION", "true").lower() == "false":
        return
    cfg = _get_config()
    if not cfg["twilio_auth_token"] or not cfg["domain"]:
        raise HTTPException(503, "Twilio signature configuration missing")
    form = await request.form()
    # Validate the configured public URL, independent of proxy/Host headers.
    url = f"https://{cfg['domain']}{request.url.path}"
    if request.url.query:
        url += "?" + request.url.query
    if not RequestValidator(cfg["twilio_auth_token"]).validate(url, form, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403, "Invalid Twilio signature")


class OutgoingCallRequest(BaseModel):
    request_id: str
    to: str
    authorized_identity_fields: list[str] = []
    voice: str | None = None

    @field_validator("to")
    @classmethod
    def validate_phone_number(cls, value: str) -> str:
        return phone_number(value)

    @field_validator("voice")
    @classmethod
    def validate_voice(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_voice(value):
            raise ValueError("Unknown voice; see /voices")
        return value.lower() if value else None


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/prompts", dependencies=[Depends(_validate_bearer_token)])
async def prompts() -> list[dict]:
    return [{"key": p.key, "name": p.name, "description": p.description, "required_context": p.required_context}
            for p in scenarios.list()]


@app.get("/voices", dependencies=[Depends(_validate_bearer_token)])
async def voices() -> list[dict]:
    return list_voices()


@app.post("/outgoing-call", dependencies=[Depends(_validate_bearer_token)])
async def outgoing_call(body: OutgoingCallRequest) -> dict:
    try:
        return await place_call(**body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/incoming-call", dependencies=[Depends(_validate_twilio_signature)])
async def incoming_call(request: Request) -> PlainTextResponse:
    form = await request.form()
    sid = str(form.get("CallSid", ""))
    if not sid:
        raise HTTPException(400, "CallSid required")
    number = incoming_number(str(form.get("From", "")))
    row = db.by_sid(sid)
    if row is None:
        _check_incoming_rate_limit(number or "unknown")
        if not config()["domain"]:
            raise HTTPException(503, "DOMAIN is required")
        try:
            row = db.create_call(CallBrief(goal="Answer the incoming call, establish its purpose and take a message or help with scheduling.",
                                          recipient_context=recipient_context(),
                                          calendar_hold_minutes=int(os.getenv("CALENDAR_HOLD_MINUTES", "60"))),
                                 direction="incoming", number=number, call_sid=sid,
                                 caller_name=_sanitize_caller_name(str(form.get("CallerName", ""))))
        except IntegrityError:
            row = db.by_sid(sid)
        assert row is not None
        db.update_call(row.id, authorized_identity_fields=["name"])
    evidence_cipher(row.id)
    return PlainTextResponse(media_twiml(row), media_type="text/xml")


@app.post("/call-status/{call_id}", dependencies=[Depends(_validate_twilio_signature)])
async def call_status(call_id: str, request: Request) -> PlainTextResponse:
    form = await request.form()
    sid = str(form.get("CallSid", ""))
    if not sid:
        raise HTTPException(400, "CallSid required")
    try:
        provider_status(call_id, sid, str(form.get("CallStatus", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return PlainTextResponse("")


@app.websocket("/media-stream/{call_id}")
async def media_stream(websocket: WebSocket, call_id: str) -> None:
    await websocket.accept()
    claimed = False
    try:
        row = require_call(call_id)
        async with asyncio.timeout(10):
            while True:
                event = await websocket.receive_json()
                if event.get("event") == "start":
                    start = event["start"]
                    break
        if not secrets.compare_digest(str(start.get("customParameters", {}).get("token", "")), row.media_token):
            await websocket.close(code=1008)
            return
        if start.get("callSid") != row.call_sid:
            # Outbound media can arrive before the REST create response/callback.
            from .call_service import bind_sid
            if row.direction != "outgoing" or row.call_sid or row.status not in {"dialing", "ringing", "needs_reconciliation"}:
                await websocket.close(code=1008)
                return
            bind_sid(row.id, start["callSid"])
        fmt = start.get("mediaFormat", {})
        if fmt != {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1}:
            raise ValueError("Unsupported media format")
        evidence_cipher(row.id)
        claimed = db.update_call(row.id, expected=["dialing", "ringing", "needs_reconciliation"], status="live", media_started=True)
        if not claimed:
            await websocket.close(code=1008)
            return
        await LiveCall(require_call(row.id), websocket, start["streamSid"]).run()
    except Exception:
        if claimed:
            db.update_call(call_id, status="needs_reconciliation", media_ended=True,
                           error="Media session failed; saved evidence retained.")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
