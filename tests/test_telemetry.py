import json
import logging
from types import SimpleNamespace

from src import finalization, live, mcp_server, persistence as db
from src.domain import CallBrief, CallOutcome
from src.privacy import encrypt_evidence
from src.telemetry import JsonFormatter, failure, report


def part(speaker, start, end):
    return {"id": f"f{start}", "speaker": speaker, "text": "private words", "start_ms": start, "end_ms": end}


def test_report_condenses_reply_times():
    row = SimpleNamespace(usage={"replies_ms": [1000, 100, 1600]}, direction="outgoing", scenario="other", voice=None, end_reason="x",
                          dialed_at=None, created_at="2026-01-01T00:00:00+00:00", ended_at="2026-01-01T00:00:30+00:00")
    result = report(row)
    assert (result["reply_ms_median"], result["reply_ms_worst"], result["talked_over"]) == (1000, 1600, 1)
    assert result["seconds"] == 30


def test_a_reply_is_timed_once_from_the_end_of_their_speech(isolated_calls, monkeypatch):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(live.time, "monotonic", lambda: clock.now)
    call = live.LiveCall(db.create_call(CallBrief(goal="Book.")), None, "MZ")
    call.last_heard = 10.0
    for clock.now in (11.5, 11.6, 11.7, 14.0):  # One utterance, then more from us with nothing said in between.
        call.time_reply()
    assert call.usage["replies_ms"] == [1500]
    assert live.loud(b"\x90") and not live.loud(b"\xe0") and live.audible(b"\xe0")


def test_failures_say_where_but_not_what(caplog):
    try:
        CallBrief.model_validate({"goal": {"secret": "555-0100"}})
    except ValueError as exc:
        with caplog.at_level(logging.INFO):
            failure("dial", exc, "c1")
    line = json.loads(JsonFormatter().format(caplog.records[-1]))
    assert line["level"] == "error" and line["where"] == "dial" and line["error"] == "ValidationError"
    assert "555" not in json.dumps(line)


async def test_finished_call_is_logged_and_kept_without_private_content(isolated_calls, monkeypatch, caplog):
    async def extracted(*args, **kwargs):
        return CallOutcome(result="information", summary="Took a message.")
    monkeypatch.setattr(finalization, "extract", extracted)
    row = db.create_call(CallBrief(goal="Answer."), direction="incoming", number="+12025550123")
    db.update_call(row.id, status="finalizing", ended_at=db.now(), end_reason="remote_hangup", usage={"replies_ms": [1500]},
                   evidence=encrypt_evidence(row.id, [part("user", 0, 1000), part("assistant", 2500, 3000)]))
    with caplog.at_level(logging.INFO):
        await finalization.finalize(db.get_call(row.id))
    line = next(JsonFormatter().format(r) for r in caplog.records if r.message == "call_finished")
    assert json.loads(line)["reply_ms_median"] == 1500
    assert "2025550123" not in line and "private words" not in line
    [kept] = await mcp_server.call_metrics()
    assert kept["reply_ms_median"] == 1500 and kept["end_reason"] == "remote_hangup"


async def test_transcript_is_readable_redacted_and_off_by_default(isolated_calls, monkeypatch):
    monkeypatch.setattr("src.privacy.load_sensitive_user_info", lambda: {"member_id": "98761234"})
    row = db.create_call(CallBrief(goal="Book."))
    said = [("user", "Number?", 0), ("assistant", "It's 9876", 900), ("assistant", "1234.", 1500)]
    db.update_call(row.id, evidence=encrypt_evidence(row.id, [{**part(who, at, at + 400), "text": text} for who, text, at in said]))
    result = await mcp_server.call_transcript(row.id)
    assert [t["speaker"] for t in result["turns"]] == ["them", "agent"]
    assert "9876" not in str(result) and "1234" not in str(result["turns"])
    assert "call_transcript" not in {t.name for t in await mcp_server.mcp.list_tools()}
