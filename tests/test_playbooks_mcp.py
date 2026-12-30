import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import call_service as service, mcp_server
from src.playbooks import playbooks


@pytest.fixture
def dialler(isolated_calls, monkeypatch):
    client = MagicMock()
    client.calls.create.return_value = MagicMock(sid="CA1")
    monkeypatch.setattr(service, "twilio", lambda: client)
    monkeypatch.setattr(service, "review", AsyncMock(return_value=[]))
    return client


def place(request, ctx=None, **extra):
    return mcp_server.place_call(request, "+14155551234", "Clinic", "Book my physical", ["Yearly physical"], [], ctx=ctx, **extra)


async def test_playbook_names_fields_but_never_values_and_includes_history(isolated_calls):
    from src.domain import CallBrief
    old = isolated_calls.create_call(CallBrief(goal="Earlier"), number="+14155551234")
    isolated_calls.update_call(old.id, summary="They close at 5.", status="completed")
    result = await mcp_server.prepare_call("medical_appointment", "+1 (415) 555-1234")
    assert result["on_file"] == ["date_of_birth", "ssn_last_four"] and result["usually_shared"] == ["date_of_birth"]
    assert result["earlier_calls"][0]["summary"] == "They close at 5."
    assert "9876" not in json.dumps(result) and "1990" not in json.dumps(result)
    assert (await mcp_server.get_call_outcome(result["request_id"]))["status"] == "awaiting_info"


async def test_every_playbook_is_offered_to_the_client(isolated_calls):
    tool = next(t for t in await mcp_server.mcp.list_tools() if t.name == "prepare_call")
    assert all(f"- {key}: " in tool.description for key in playbooks())


async def test_secrets_typed_into_a_plan_are_not_saved(isolated_calls, dialler):
    request = service.prepare_call("other")["request_id"]
    await mcp_server.place_call(request, "+14155551234", "Bank", "Ask about a fee", ["SSN ends 9876", "or 078-05-1120"], [])
    saved = json.dumps(isolated_calls.get_call(request).brief)
    assert "9876" not in saved and "1120" not in saved


class FakeContext:
    """An MCP client that shows elicitation forms to the human."""
    def __init__(self, action="accept", data=None, supported=True):
        self.action, self.data, self.asked = action, data or {}, []
        self.session = MagicMock()
        self.session.check_client_capability.return_value = supported

    async def elicit(self, message, schema):
        self.asked.append(schema.model_json_schema()["properties"])
        return MagicMock(action=self.action, data=schema(**self.data))


async def test_identity_consent_comes_from_the_owner_when_the_client_can_ask(isolated_calls, dialler):
    def ready():
        return service.prepare_call("medical_appointment")["request_id"]
    dismissed = await place(ready(), FakeContext(action="cancel"), share=["ssn_last_four"])
    assert dismissed["status"] == "not_placed"
    dialler.calls.create.assert_not_called()
    # The owner's form overrides what the client model claimed was authorized.
    request, ctx = ready(), FakeContext(data={"date_of_birth": True, "ssn_last_four": False})
    assert (await place(request, ctx, share=["date_of_birth", "ssn_last_four"]))["status"] == "ringing"
    assert sorted(ctx.asked[0]) == ["date_of_birth", "ssn_last_four"]
    assert isolated_calls.get_call(request).authorized_identity_fields == ["date_of_birth", "name"]
    # Without elicitation the client's explicit list stands, and a retry never asks again.
    request = ready()
    await place(request, FakeContext(supported=False), share=["ssn_last_four"])
    assert isolated_calls.get_call(request).authorized_identity_fields == ["name", "ssn_last_four"]
    again = FakeContext()
    await place(request, again, share=["ssn_last_four"])
    assert again.asked == [] and dialler.calls.create.call_count == 2


@pytest.mark.filterwarnings("ignore:Unclosed <MemoryObjectReceiveStream:ResourceWarning")
def test_mcp_mount_lifespan_and_auth(isolated_calls):
    from fastapi.testclient import TestClient
    from src.app import app
    with TestClient(app, base_url="http://localhost:2255") as client:
        assert client.post("/mcp/", json={}).status_code == 401
        response = client.post("/mcp/", headers={"Authorization": "Bearer test-bearer-token", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        assert response.status_code == 200
        assert '"serverInfo"' in response.text
        headers = {"Authorization": "Bearer test-bearer-token", "Accept": "application/json, text/event-stream",
                   "Mcp-Session-Id": response.headers["mcp-session-id"]}
        assert client.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
        listed = client.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert listed.status_code == 200 and '"prepare_call"' in listed.text and '"discuss_call"' not in listed.text
        assert client.delete("/mcp/", headers=headers).status_code == 200
    # MCP 1.27.2 does not close its per-POST SSE reader on successful responses
    # (streamable_http.py's POST SSE branch). It is an in-memory queue, not an
    # application socket. Collect it here under this specific upstream warning
    # filter so all other resource/coroutine warnings remain test failures.
    import gc
    gc.collect()


async def test_messages_taken_on_the_owners_line_can_be_read_back(isolated_calls):
    from src.call_service import incoming_brief
    row = isolated_calls.create_call(incoming_brief(), direction="incoming", number="+14155551234", caller_name="JORDAN")
    isolated_calls.update_call(row.id, status="completed", summary="Jordan moved board games to Saturday.")
    service.prepare_call("other")  # A plan that was never placed is not a call.
    calls = await mcp_server.recent_calls()
    assert [(c["caller_id"], c["summary"]) for c in calls] == [("JORDAN", "Jordan moved board games to Saturday.")]
    assert len(await mcp_server.recent_calls(incoming_only=False)) == 1
