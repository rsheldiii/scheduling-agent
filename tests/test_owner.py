import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import live, mcp_server, owner
from src.domain import CallBrief


@pytest.fixture
def call(isolated_calls):
    row = isolated_calls.create_call(CallBrief(goal="Book the vet.", recipient="Example Vet"))
    isolated_calls.update_call(row.id, status="live")
    runtime = live.LiveCall(isolated_calls.get_call(row.id), None, "MZ")
    runtime.connection = SimpleNamespace(session=SimpleNamespace(instructions=SimpleNamespace(append=AsyncMock())))
    yield runtime
    for task in runtime.tasks:
        task.cancel()
    owner.forget(row.id)


async def ask(runtime):
    return await runtime.tools.execute("ask_owner", json.dumps({"question": "What medication is Biscuit on?"}))


def told(runtime):
    return runtime.connection.session.instructions.append.call_args.kwargs["content"]


async def test_nobody_waiting_means_the_agent_is_told_at_once(call):
    assert (await ask(call))["status"] == "unavailable"


async def test_client_without_forms_gets_the_question_and_can_answer(call, isolated_calls):
    waiting = asyncio.create_task(mcp_server.get_call_outcome(call.row.id))
    await asyncio.sleep(0)
    assert (await ask(call))["status"] == "asked"
    assert (await ask(call))["status"] == "unavailable"  # One at a time.
    returned = await asyncio.wait_for(waiting, 3)
    assert returned["owner_question"] == "What medication is Biscuit on?" and returned["status"] == "live"
    assert (await mcp_server.answer_question(call.row.id, "just apoquel"))["delivered"]
    await asyncio.gather(*call.tasks)
    assert "just apoquel" in told(call)
    assert "apoquel" in isolated_calls.get_call(call.row.id).brief["facts"][-1]  # The report knows what was decided.
    assert call.usage["owner_questions"][0]["result"] == "answered"
    assert not (await mcp_server.answer_question(call.row.id, "late"))["delivered"]


async def test_owner_answers_in_a_form_when_the_client_has_one(call, isolated_calls):
    ctx = MagicMock(report_progress=AsyncMock())
    ctx.session.check_client_capability.return_value = True

    async def elicit(message, schema):
        assert "Example Vet" in message and "medication" in message
        isolated_calls.update_call(call.row.id, status="completed")
        return MagicMock(action="accept", data=schema(answer="apoquel"))
    ctx.elicit = elicit
    owner.watching(call.row.id)
    await ask(call)
    result = await asyncio.wait_for(mcp_server.get_call_outcome(call.row.id, ctx=ctx), 3)
    await asyncio.gather(*call.tasks)
    assert result["status"] == "completed" and "apoquel" in told(call)


async def test_silence_from_the_owner_is_never_an_answer(call, monkeypatch):
    monkeypatch.setattr(owner, "ANSWER_SECONDS", .05)
    owner.watching(call.row.id)
    await ask(call)
    await asyncio.gather(*call.tasks)
    assert "didn't answer" in told(call) and call.usage["owner_questions"][0]["result"] == "timed_out"
    assert owner.pending(call.row.id) is None


async def test_no_answer_after_goodbye_stays_quiet(call, monkeypatch):
    monkeypatch.setattr(owner, "ANSWER_SECONDS", .05)
    owner.watching(call.row.id)
    await ask(call)
    call.request_close(farewell_spoken=True)
    await asyncio.gather(*call.tasks)
    call.connection.session.instructions.append.assert_not_called()


async def test_strangers_calling_in_cannot_reach_the_owner(isolated_calls):
    row = isolated_calls.create_call(CallBrief(goal="Answer."), direction="incoming")
    owner.watching(row.id)
    assert (await ask(live.LiveCall(row, None, "MZ")))["status"] == "unavailable"
    owner.forget(row.id)
