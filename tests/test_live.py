import asyncio
import base64
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import live
from src.domain import CallBrief
from src.completion import Completion
from src.privacy import decrypt_evidence

AUDIO = base64.b64encode(b"\xff" * 160).decode()
SPEECH = base64.b64encode(b"\x90" * 160).decode()


class FakeConnection:
    def __init__(self, final_event=True):
        self.events = asyncio.Queue()
        self.sent_audio = []
        self.results = []
        self.continuations = 0
        self.final_event = final_event
        self.session = SimpleNamespace(start=self.start, close=self.close,
            input_audio=SimpleNamespace(append=self.audio), instructions=SimpleNamespace(append=AsyncMock()),
            commentary=SimpleNamespace(append=AsyncMock()))
        self.response = SimpleNamespace(item=SimpleNamespace(create=self.result), create=self.continue_response)

    async def start(self, **kwargs):
        self.config = kwargs["session"]
        await self.events.put({"type": "session.started", "session": {"id": "live1"}})

    async def audio(self, **kwargs):
        self.sent_audio.append(kwargs["audio"])

    async def result(self, **kwargs):
        self.results.append(kwargs["item"])

    async def continue_response(self, **kwargs):
        self.continuations += 1

    async def close(self, **kwargs):
        if self.final_event:
            await self.events.put({"type": "session.closed", "usage": {"seconds": 4}, "reason": "close_requested"})

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.events.get()


class FakePhone:
    def __init__(self):
        self.events = asyncio.Queue()
        self.played = []

    async def receive_json(self):
        return await self.events.get()

    async def send_json(self, event):
        self.played.append(event)
        if event["event"] == "mark":
            await self.events.put(event)


def backend(response_id, kind, **fields):
    data = {"type": kind, **fields}
    if kind in {"response.created", "response.completed"}:
        data["response"] = {"id": response_id, "output": [], "usage": {"total_tokens": 20}}
    else:
        data["response_id"] = response_id
    return {"type": "response.event", "delegation_id": "d1", "event": data}


@pytest.fixture(autouse=True)
def isolated(isolated_calls, monkeypatch):
    monkeypatch.setattr(live, "hangup", AsyncMock())
    monkeypatch.setenv("LIVE_CLOSE_TIMEOUT_SECONDS", ".05")
    monkeypatch.setattr(live, "assess_completion", AsyncMock(return_value=Completion(
        should_close=False, goodbye_already_spoken=False, evidence_ids=[])))


def setup_call(db, monkeypatch, *, final=True):
    row = db.create_call(CallBrief(goal="Test"))
    db.update_call(row.id, status="live", call_sid="CA1")
    conn = FakeConnection(final)
    phone = FakePhone()
    @asynccontextmanager
    async def connect():
        yield conn
    @asynccontextmanager
    async def client():
        yield SimpleNamespace(live=SimpleNamespace(connect=connect))
    monkeypatch.setattr(live, "openai_client", client)
    return live.LiveCall(db.get_call(row.id), phone, "MZ1"), conn, phone


async def wait_until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.01)


async def test_slow_backend_does_not_stop_duplex_audio(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    slow = asyncio.Event()
    begun = asyncio.Event()
    async def execute(*args):
        begun.set()
        await slow.wait()
        return {"status": "ok"}
    runtime.tools.execute = execute
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    for kind, fields in [
        ("response.created", {}),
        ("response.output_item.done", {"item": {"type": "function_call", "call_id": "tool1", "name": "recall_calls", "arguments": '{"query":"hospital"}'}}),
        ("response.completed", {})]:
        await conn.events.put(backend("r1", kind, **fields))
    await begun.wait()
    await conn.events.put({"type": "session.output_audio.delta", "delta": AUDIO})
    await phone.events.put({"event": "media", "media": {"payload": AUDIO}})
    await conn.events.put({"type": "session.input_transcript.delta", "delta": "Actually tomorrow", "start_ms": 100, "end_ms": 350})
    await wait_until(lambda: len(conn.sent_audio) >= 3 and len(phone.played) >= 2)
    assert not conn.results
    slow.set()
    await wait_until(lambda: conn.continuations == 1)
    assert '"conversation_changed": true' in conn.results[0]["output"]
    await conn.events.put(backend("r1", "response.completed"))  # Redelivery cannot rerun tools.
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)
    saved = isolated_calls.get_call(runtime.row.id)
    assert saved.usage["final_confirmed"] and saved.usage["voice"]["seconds"] == 4
    assert conn.continuations == 1 and len(conn.results) == 1
    assert decrypt_evidence(saved.id, saved.evidence)[0]["text"] == "Actually tomorrow"
    assert saved.status == "finalizing"
    live.hangup.assert_awaited_once_with("CA1")


async def test_all_function_outputs_precede_single_continuation(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    runtime.tools.execute = AsyncMock(return_value={"status": "ok"})
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    await conn.events.put(backend("r1", "response.created"))
    for call_id in ("a", "b"):
        await conn.events.put(backend("r1", "response.output_item.done", item={"type": "function_call", "call_id": call_id, "name": "recall_calls", "arguments": "{}"}))
    await conn.events.put(backend("r1", "response.completed"))
    await wait_until(lambda: conn.continuations == 1)
    assert [r["call_id"] for r in conn.results] == ["a", "b"]
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)


async def test_duration_limit_without_final_usage_event(isolated_calls, monkeypatch):
    monkeypatch.setenv("MAX_CALL_DURATION_SECONDS", ".15")
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch, final=False)
    await asyncio.wait_for(runtime.run(), 2)
    saved = isolated_calls.get_call(runtime.row.id)
    assert saved.end_reason == "duration_limit"
    assert saved.usage["final_confirmed"] is False
    assert len(conn.sent_audio) >= 3  # Silence still advances Live's clock.
    live.hangup.assert_awaited_once()


async def test_start_failure_still_hangs_up_and_finalizes(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    conn.session.start = AsyncMock(side_effect=RuntimeError("private upstream error"))
    await runtime.run()
    saved = isolated_calls.get_call(runtime.row.id)
    assert saved.status == "finalizing"
    assert "private upstream error" not in str(saved.model_dump())
    live.hangup.assert_awaited_once()


async def test_input_overflow_ends_instead_of_dropping_time(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    await phone.events.put({"event": "media", "media": {"payload": base64.b64encode(b"\xff" * 40001).decode()}})
    await asyncio.wait_for(task, 2)
    assert isolated_calls.get_call(runtime.row.id).end_reason == "input_audio_overflow"


async def test_goodbye_waits_for_twilio_playback_ack(isolated_calls, monkeypatch):
    import time
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    runtime.ready.set()
    runtime.close_requested = time.monotonic() - 3
    runtime.last_output = time.monotonic() - 2
    runtime.unplayed.add("goodbye")
    watcher = asyncio.create_task(runtime.watch())
    await asyncio.sleep(.12)
    assert not runtime.done.is_set()
    runtime.unplayed.clear()
    await asyncio.wait_for(runtime.done.wait(), 1)
    await watcher
    assert runtime.reason == "assistant_finished"


async def test_spoken_completion_hangs_up_without_an_end_call_tool(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    monkeypatch.setattr(live, "assess_completion", AsyncMock(return_value=Completion(
        should_close=True, goodbye_already_spoken=True, evidence_ids=["f1"])))
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    await conn.events.put({"type": "session.input_transcript.delta", "delta": "It's booked. Thank you.", "start_ms": 100, "end_ms": 500})
    await conn.events.put({"type": "session.output_transcript.delta", "delta": "Thank you, goodbye.", "start_ms": 600, "end_ms": 900})
    await conn.events.put({"type": "session.output_audio.delta", "delta": SPEECH})

    async def keep_streaming_silence():  # What the real model does between utterances.
        while True:
            await conn.events.put({"type": "session.output_audio.delta", "delta": AUDIO})
            await asyncio.sleep(.05)
    silence = asyncio.create_task(keep_streaming_silence())
    await asyncio.wait_for(task, 5)
    silence.cancel()
    saved = isolated_calls.get_call(runtime.row.id)
    assert saved.end_reason == "assistant_finished"
    assert saved.usage["completion"][-1]["source"] == "supervisor"
    assert not saved.usage["tools"]  # The fallback does not depend on a model tool call.
    live.hangup.assert_awaited_once_with("CA1")
    assert not conn.session.instructions.append.called  # Don't speak a second farewell.


async def test_completion_check_cannot_close_over_new_caller_speech(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    begun, release = asyncio.Event(), asyncio.Event()
    async def assess(*args):
        begun.set()
        await release.wait()
        return Completion(should_close=True, goodbye_already_spoken=True, evidence_ids=["f1"])
    monkeypatch.setattr(live, "assess_completion", assess)
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    await conn.events.put({"type": "session.input_transcript.delta", "delta": "Goodbye", "start_ms": 100, "end_ms": 400})
    await asyncio.wait_for(begun.wait(), 2)
    await conn.events.put({"type": "session.input_transcript.delta", "delta": "Wait, the date needs changing.", "start_ms": 500, "end_ms": 900})
    await wait_until(lambda: runtime.revision == 2)
    release.set()
    await asyncio.sleep(.25)
    assert runtime.close_requested is None and not runtime.done.is_set()
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)


async def test_stale_delegated_close_is_not_executed(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    await conn.events.put(backend("r1", "response.created"))
    await conn.events.put({"type": "session.input_transcript.delta", "delta": "Actually, I need to correct that.", "start_ms": 100, "end_ms": 500})
    await conn.events.put(backend("r1", "response.output_item.done", item={"type": "function_call", "call_id": "end1", "name": "request_end_call", "arguments": '{"reason":"Finished"}'}))
    await conn.events.put(backend("r1", "response.completed"))
    await wait_until(lambda: bool(conn.results))
    assert runtime.close_requested is None
    assert '"not_executed"' in conn.results[0]["output"]
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)


async def test_outgoing_call_lets_them_speak_first(isolated_calls, monkeypatch):
    monkeypatch.setattr(live, "OPENING_WAIT_SECONDS", .3)
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    await phone.events.put({"event": "media", "media": {"payload": SPEECH}})
    task = asyncio.create_task(runtime.run())
    await asyncio.sleep(.6)
    assert not conn.session.commentary.append.called
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)


async def test_outgoing_call_opens_if_they_pick_up_silently(isolated_calls, monkeypatch):
    monkeypatch.setattr(live, "OPENING_WAIT_SECONDS", .2)
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    task = asyncio.create_task(runtime.run())
    await asyncio.sleep(.6)
    conn.session.commentary.append.assert_awaited_once()
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)


async def test_speech_during_startup_does_not_delay_the_rest_of_the_call(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    runtime.audio.extend(b"\x90" * 1600 + b"\xff" * 24000)  # "Hello?" and then three quiet seconds.
    runtime.ready.set()
    runtime.connection = conn
    sender = asyncio.create_task(runtime.send_input())
    await wait_until(lambda: len(runtime.audio) <= 800)
    sender.cancel()
    assert conn.sent_audio[:10] == [SPEECH] * 10  # Their words are kept; only the wait is skipped.


async def test_greeting_is_once_and_tool_audit_contains_no_identity_value(isolated_calls, monkeypatch):
    runtime, conn, phone = setup_call(isolated_calls, monkeypatch)
    runtime.row.authorized_identity_fields = ["ssn_last_four"]
    monkeypatch.setattr(live, "OPENING_WAIT_SECONDS", 0)
    task = asyncio.create_task(runtime.run())
    await runtime.ready.wait()
    await conn.events.put({"type": "session.started", "session": {"id": "live1"}})
    await conn.events.put(backend("r1", "response.created"))
    await conn.events.put(backend("r1", "response.output_item.done", item={"type": "function_call", "call_id": "identity1", "name": "get_identity_field", "arguments": '{"field":"ssn_last_four","purpose":"Requested verification"}'}))
    await conn.events.put(backend("r1", "response.completed"))
    await wait_until(lambda: bool(conn.results))
    assert "9876" in conn.results[0]["output"]
    assert "9876" not in str(runtime.usage)
    assert runtime.usage["tools"][0]["status"] == "authorized"
    await asyncio.sleep(.25)
    conn.session.commentary.append.assert_awaited_once()
    await phone.events.put({"event": "stop"})
    await asyncio.wait_for(task, 2)


async def test_key_presses_follow_speech_and_withhold_private_digits(isolated_calls, monkeypatch):
    from src.call_tools import CallTools
    row = isolated_calls.create_call(CallBrief(goal="Check a prescription"), number="+14155551234")
    phone = SimpleNamespace(send_json=AsyncMock())
    call = live.LiveCall(row, phone, "MZ1")
    call.output.put_nowait(("1", SPEECH))
    assert (await call.tools.execute("press_keys", '{"digits": "1w2#"}'))["status"] == "pressed"
    task = asyncio.create_task(call.send_output())
    await call.output.join()
    task.cancel()
    sent = [c.args[0] for c in phone.send_json.call_args_list]
    assert [m["event"] for m in sent] == ["media", "mark", "dtmf"]
    assert sent[-1] == {"event": "dtmf", "streamSid": "MZ1", "dtmf": {"digits": "1w2#"}}
    pressed = []
    tools = CallTools(row, lambda: None, pressed.append)
    assert (await tools.execute("press_keys", '{"digits": "9w8w76"}'))["status"] == "not_authorized" and not pressed
    assert (await tools.execute("press_keys", '{"digits": "call"}'))["status"] == "error"
    row.authorized_identity_fields = ["name", "ssn_last_four"]
    assert (await tools.execute("press_keys", '{"digits": "9876"}'))["status"] == "pressed" and pressed == ["9876"]
