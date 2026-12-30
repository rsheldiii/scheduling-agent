import json
from unittest.mock import AsyncMock, MagicMock
import pytest

from src.domain import Preparation, BriefPlan, Question


def plan(*questions, reply="", **brief):
    return Preparation(scenario="custom", reply=reply, brief=BriefPlan(goal="Book an appointment", questions=list(questions), **brief))


@pytest.fixture
def planner(isolated_calls, monkeypatch):
    from src import preparation
    extracted = AsyncMock()
    monkeypatch.setattr(preparation, "extract", extracted)
    return extracted


async def test_first_turn_cites_only_supplied_history_and_classifies_items(isolated_calls, planner):
    from src import mcp_server
    planner.return_value = Preparation(scenario="invented", reply="Look up the branch, then ask about times.", brief=BriefPlan(
        goal="Book an appointment", history_call_ids=["invented-id"], identity_fields=["ssn_last_four", "name", "passport"],
        questions=[Question(id="acceptable_times", text="Which times work?", why="Bounds what may be accepted"),
                   Question(id="branch", text="Which branch?", resolver="client"),
                   Question(id="parking", text="Need parking?", required=False)]))
    result = await mcp_server.discuss_call("Book an appointment", to="+1 (415) 555-1234")
    assert result["scenario"] == "custom" and not result["ready"]
    assert [(i["id"], i["resolver"]) for i in result["open_items"]] == [
        ("acceptable_times", "owner"), ("branch", "client"), ("parking", "owner")]
    assert result["reply"].startswith("Look up") and "resolver=client" in result["next_step"]
    assert result["identity_fields_requested"] == ["ssn_last_four"]
    row = isolated_calls.get_call(result["request_id"])
    assert row.brief["history_call_ids"] == []
    assert row.counterparty_number == "+14155551234"
    assert "9876" not in json.dumps(planner.call_args.args[2])
    assert "ssn_last_four" in result["identity_fields_available"]
    status = await mcp_server.get_call_outcome(row.id)
    assert status["status"] == "awaiting_info"


async def test_answers_are_replanned_and_can_open_new_items(isolated_calls, planner):
    from src import call_service as service
    planner.return_value = plan(Question(id="patient_status", text="New or existing patient?"))
    first = await service.discuss_call("Book a checkup, my SSN ends 9876")
    planner.return_value = plan(Question(id="insurance", text="Which insurer?"), facts=["New patient"])
    second = await service.discuss_call("They moved to Elm St", first["request_id"], answers={"patient_status": "new"})
    sent = planner.call_args.args[2]
    assert sent["current_brief"]["answers"] == {"patient_status": "new"}
    assert [t["role"] for t in sent["dialogue"]] == ["client", "agent", "client"]
    assert "9876" not in json.dumps(sent) and "9876" not in json.dumps(isolated_calls.dialogue(first["request_id"]))
    assert not second["ready"] and [i["id"] for i in second["open_items"]] == ["insurance"]
    saved = isolated_calls.get_call(first["request_id"]).brief
    assert saved["answers"] == {"patient_status": "new"}  # the owner's words outlive the dropped question
    assert [q["id"] for q in saved["questions"]] == ["patient_status", "insurance"]
    planner.return_value = plan(facts=["New patient", "Insurer: Acme"])
    third = await service.discuss_call("", first["request_id"], answers={"insurance": "Acme"})
    assert third["ready"] and third["open_items"] == [] and "place_call" in third["next_step"]


async def test_planning_is_bounded_and_failed_turns_leave_no_dialable_request(isolated_calls, planner, monkeypatch):
    from src import call_service as service
    planner.side_effect = TimeoutError("model unavailable")
    with pytest.raises(TimeoutError):
        await service.discuss_call("Book a table")
    assert isolated_calls.calls_in("awaiting_info") == []
    monkeypatch.setenv("PLANNING_MAX_TURNS", "2")
    planner.side_effect = None
    planner.return_value = plan(Question(id="party_size", text="How many?"))
    first = await service.discuss_call("Book a table")
    assert first["turns_remaining"] == 1
    planner.side_effect = TimeoutError("model unavailable")
    with pytest.raises(TimeoutError):
        await service.discuss_call("For Friday", first["request_id"])
    planner.side_effect = None
    assert (await service.discuss_call("For Friday", first["request_id"]))["turns_remaining"] == 0
    calls = planner.call_count
    capped = await service.discuss_call("And a window seat", first["request_id"], answers={"party_size": "two"})
    assert planner.call_count == calls and "limit" in capped["reply"] and "new request" in capped["next_step"]
    assert isolated_calls.get_call(first["request_id"]).brief["answers"] == {}


async def test_placed_call_cannot_be_replanned(isolated_calls, planner):
    from src import call_service as service
    planner.return_value = plan()
    first = await service.discuss_call("Call and say hello", to="+14155551234")
    isolated_calls.update_call(first["request_id"], status="ringing")
    result = await service.discuss_call("Actually say goodbye", first["request_id"])
    assert result["status"] == "ringing" and planner.call_count == 1


class FakeContext:
    """An MCP client that shows elicitation forms to the human."""
    def __init__(self, action="accept", data=None, supported=True):
        self.action, self.data, self.asked = action, data or {}, []
        self.session = MagicMock()
        self.session.check_client_capability.return_value = supported

    async def elicit(self, message, schema):
        self.asked.append(schema.model_json_schema()["properties"])
        return MagicMock(action=self.action, data=schema(**self.data))


async def test_owner_items_are_elicited_from_the_human_when_supported(isolated_calls, planner):
    from src import mcp_server
    owner, lookup = Question(id="acceptable_times", text="Which times work?"), Question(id="branch", text="Which branch?", resolver="client")
    planner.side_effect = [plan(owner, lookup, reply="Need times."), plan(lookup)]
    ctx = FakeContext(data={"acceptable_times": "Tuesdays"})
    result = await mcp_server.discuss_call("Book an appointment", ctx=ctx)
    assert list(ctx.asked[0]) == ["acceptable_times"]  # client-resolvable items are not put to the human
    assert result["owner_answered_directly"] == ["acceptable_times"]
    assert [i["id"] for i in result["open_items"]] == ["branch"]
    assert planner.call_args.args[2]["current_brief"]["answers"] == {"acceptable_times": "Tuesdays"}
    for ctx in (FakeContext(supported=False), FakeContext(action="decline")):
        planner.side_effect = [plan(owner)]
        result = await mcp_server.discuss_call("Book an appointment", ctx=ctx)
        assert [i["id"] for i in result["open_items"]] == ["acceptable_times"]


async def test_identity_consent_comes_from_the_owner_when_the_client_can_ask(isolated_calls, planner, monkeypatch):
    from src import call_service as service, mcp_server
    client = MagicMock()
    client.calls.create.return_value = MagicMock(sid="CA1")
    monkeypatch.setattr(service, "twilio", lambda: client)
    planner.return_value = plan(identity_fields=["date_of_birth", "ssn_last_four"])
    async def ready():
        return (await service.discuss_call("Book my physical", to="+14155551234"))["request_id"]
    dismissed = await mcp_server.place_call(await ready(), "+14155551234", ["ssn_last_four"], ctx=FakeContext(action="cancel"))
    assert "Not placed" in dismissed["error"]
    client.calls.create.assert_not_called()
    # The owner's form overrides what the client model claimed was authorized.
    request = await ready()
    ctx = FakeContext(data={"date_of_birth": True, "ssn_last_four": False})
    assert (await mcp_server.place_call(request, "+14155551234", ["ssn_last_four"], ctx=ctx))["status"] == "ringing"
    assert sorted(ctx.asked[0]) == ["date_of_birth", "ssn_last_four"]
    assert isolated_calls.get_call(request).authorized_identity_fields == ["date_of_birth", "name"]
    # Without elicitation the client's explicit list stands, and a retry never asks again.
    request = await ready()
    await mcp_server.place_call(request, "+14155551234", ["ssn_last_four"], ctx=FakeContext(supported=False))
    assert isolated_calls.get_call(request).authorized_identity_fields == ["name", "ssn_last_four"]
    again = FakeContext()
    await mcp_server.place_call(request, "+14155551234", ctx=again)
    assert again.asked == [] and client.calls.create.call_count == 2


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
        assert listed.status_code == 200 and '"discuss_call"' in listed.text and '"prepare_call"' not in listed.text
        assert client.delete("/mcp/", headers=headers).status_code == 200
    # MCP 1.27.2 does not close its per-POST SSE reader on successful responses
    # (streamable_http.py's POST SSE branch). It is an in-memory queue, not an
    # application socket. Collect it here under this specific upstream warning
    # filter so all other resource/coroutine warnings remain test failures.
    import gc
    gc.collect()
