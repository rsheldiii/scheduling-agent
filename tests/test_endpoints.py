from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

import pytest
from httpx import ASGITransport, AsyncClient
from twilio.request_validator import RequestValidator

from src import server
from src.domain import CallBrief


@pytest.fixture(autouse=True)
def isolated(isolated_calls, monkeypatch):
    import src.call_service as service
    monkeypatch.setattr(server, "config", service.config)
    monkeypatch.setattr(server, "evidence_cipher", lambda _: None)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=server.app), base_url="http://test",
                           headers={"Authorization": "Bearer test-bearer-token"}) as client:
        yield client


async def test_health_prompts_voices_and_auth(client):
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert (await client.get("/prompts")).json()[0]["key"]
    assert (await client.get("/voices")).json()[0]["id"]
    assert (await client.get("/prompts", headers={"Authorization": "Bearer wrong"})).status_code == 401


async def test_outgoing_requires_prepared_request_and_valid_number(client, monkeypatch):
    assert (await client.post("/outgoing-call", json={"to": "+14155551234"})).status_code == 422
    assert (await client.post("/outgoing-call", json={"request_id": "x", "to": "abc", "brief": {"goal": "Book a table"}})).status_code == 422
    place = AsyncMock(return_value={"status": "ringing"})
    monkeypatch.setattr(server, "place_call", place)
    assert (await client.post("/outgoing-call", json={"request_id": "x", "to": "+1 (415) 555-1234", "brief": {"goal": "Book a table"}})).status_code == 200
    assert place.call_args.kwargs["to"] == "+14155551234"


async def test_incoming_is_durable_deduplicated_and_uses_configured_host(client, isolated_calls):
    data = {"From": "+14155551234", "CallSid": "CAin"}
    first = await client.post("/incoming-call", data=data, headers={"Host": "evil.example"})
    second = await client.post("/incoming-call", data=data)
    assert first.status_code == second.status_code == 200
    assert first.text == second.text
    row = isolated_calls.by_sid("CAin")
    assert row.counterparty_number == "+14155551234"
    xml = ET.fromstring(first.text)
    stream = xml.find("Connect/Stream")
    assert stream.attrib["url"] == f"wss://test.example.com/media-stream/{row.id}"
    assert stream.find("Parameter").attrib["value"] == row.media_token
    assert "evil.example" not in first.text
    assert row.authorized_identity_fields == ["name"]


async def test_incoming_unknown_and_rate_limit(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_INCOMING_CALLS_PER_HOUR", "1")
    assert (await client.post("/incoming-call", data={"From": "anonymous", "CallSid": "CAa"})).status_code == 200
    assert (await client.post("/incoming-call", data={"From": "anonymous", "CallSid": "CAb"})).status_code == 429
    assert (await client.post("/incoming-call", data={"From": "+14155551234", "CallSid": "CAc"})).status_code == 200


async def test_real_twilio_signature_uses_public_url(client, monkeypatch):
    monkeypatch.setenv("TWILIO_SIGNATURE_VALIDATION", "true")
    data = {"From": "+14155551234", "CallSid": "CAsigned"}
    assert (await client.post("/incoming-call", data=data)).status_code == 403
    signature = RequestValidator("test-token").compute_signature("https://test.example.com/incoming-call", data)
    result = await client.post("/incoming-call", data=data, headers={"X-Twilio-Signature": signature})
    assert result.status_code == 200


async def test_callback_sid_mismatch_rejected(client, isolated_calls):
    row = isolated_calls.create_call(CallBrief(goal="Book"))
    isolated_calls.update_call(row.id, status="ringing", call_sid="CAexpected")
    response = await client.post(f"/call-status/{row.id}", data={"CallSid": "CAwrong", "CallStatus": "completed"})
    assert response.status_code == 400
    assert isolated_calls.get_call(row.id).status == "ringing"


def test_websocket_requires_per_call_token(isolated_calls):
    from fastapi.testclient import TestClient
    row = isolated_calls.create_call(CallBrief(goal="Book"))
    isolated_calls.update_call(row.id, status="ringing", call_sid="CAsocket")
    with TestClient(server.app).websocket_connect(f"/media-stream/{row.id}") as ws:
        ws.send_json({"event": "start", "start": {"callSid": "CAsocket", "customParameters": {"token": "wrong"}}})
        assert ws.receive()["code"] == 1008
    assert isolated_calls.get_call(row.id).status == "ringing"
