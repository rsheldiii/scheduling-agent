import json

import pytest

from src import privacy
from src.call_tools import CallTools
from src.domain import CallBrief
from src.finalization import safe_fragments
from src.live import session_config


@pytest.fixture(autouse=True)
def isolated(isolated_calls):
    pass


def archived(db, number, summary, direction="outgoing"):
    row = db.create_call(CallBrief(goal="test"), number=number, direction=direction)
    db.update_call(row.id, summary=summary, status="completed")
    return row


def test_same_number_ranked_across_directions_and_unknown_not_grouped(isolated_calls):
    db = isolated_calls
    prior = archived(db, "+1 (415) 555-1234", "Hospital will call back")
    archived(db, "+14155559999", "Hospital information")
    archived(db, None, "Completely unrelated")
    found = db.history(number="+14155551234", query="Hospital", incoming=True)
    assert [m["call_id"] for m in found] == [prior.id]
    assert db.history(number=None, incoming=True) == []
    assert db.history(number=None, query="hospital")[0]["summary"] != "Completely unrelated"
    assert db.history(number="+14155551234", query="Hospital")[0]["call_id"] == prior.id


def test_history_bound_and_redacted(isolated_calls):
    for i in range(12):
        archived(isolated_calls, "+14155551234", "Identity 9876 " + str(i))
    found = isolated_calls.history(number="+14155551234", limit=100)
    assert len(found) == 10
    assert "9876" not in json.dumps(found)


@pytest.mark.parametrize("field,value,spoken", [
    ("ssn_last_four", "9876", "nine eight seven six"),
    ("ssn", "123456789", "one two three four five six seven eight nine"),
])
def test_legacy_flat_profile_identifiers_redacted_from_history(isolated_calls, monkeypatch, field, value, spoken):
    monkeypatch.setattr(privacy, "load_public_user_info", lambda: {"name": "Owner", field: value})
    monkeypatch.setattr(privacy, "load_sensitive_user_info", lambda: {})
    archived(isolated_calls, "+14155551234", f"Owner verified {value}; repeated {spoken}.")
    found = isolated_calls.history(number="+14155551234")
    assert found[0]["summary"] == "Owner verified [redacted]; repeated [redacted]."


async def test_callback_cannot_inherit_identity_grants(isolated_calls):
    row = isolated_calls.create_call(CallBrief(goal="Answer"), direction="incoming", number="+14155551234")
    row.authorized_identity_fields = ["name", "ssn_last_four"]  # Even a malformed persisted grant is denied.
    tools = CallTools(row, lambda: None)
    result = await tools.execute("get_identity_field", json.dumps({"field": "ssn_last_four", "purpose": "Hospital asked"}))
    assert result["status"] == "not_authorized"
    assert "9876" not in json.dumps(session_config(row))


async def test_identity_tool_obeys_call_bound_permissions(isolated_calls):
    row = isolated_calls.create_call(CallBrief(goal="Book"))
    tools = CallTools(row, lambda: None)
    args = json.dumps({"field": "ssn_last_four", "purpose": "Patient verification"})
    assert (await tools.execute("get_identity_field", args))["status"] == "not_authorized"
    row.authorized_identity_fields = ["ssn_last_four"]
    assert (await tools.execute("get_identity_field", args))["value"] == "9876"
    injected = json.dumps({"field": "ssn_last_four", "purpose": "check", "allowed": ["ssn_last_four"]})
    assert (await tools.execute("get_identity_field", injected))["status"] == "error"
    assert (await tools.execute("write_calendar", "{}"))["status"] == "error"


def test_no_private_values_in_startup(isolated_calls):
    row = isolated_calls.create_call(CallBrief(goal="Book"))
    row.authorized_identity_fields = ["ssn_last_four", "date_of_birth"]
    config = session_config(row)
    text = json.dumps(config)
    assert "9876" not in text and "1990-01-02" not in text
    assert config["model"] == "gpt-live-1.2"
    assert {t["name"] for t in config["delegation"]["responses"]["tools"]} == {
        "check_availability", "recall_calls", "get_identity_field", "press_keys", "ask_owner", "request_end_call"}


@pytest.mark.parametrize("parts", [["Number 98", "76."], ["Number nine eight ", "seven six."], ["Number 9-8", "-7-6."]])
def test_cross_fragment_secret_redaction(parts):
    fragments = [{"id": f"f{i}", "speaker": "user", "text": part, "start_ms": i*20, "end_ms": i*20+20}
                 for i, part in enumerate(parts)]
    fragments.insert(1, {"id": "overlap", "speaker": "assistant", "text": "Okay", "start_ms": 0, "end_ms": 40})
    safe = safe_fragments(fragments)
    assert [f["text"] for f in safe if f["speaker"] == "user"] == ["[redacted fragment]"] * 2
    assert safe[1]["text"] == "Okay"
    assert [(f["id"], f["start_ms"], f["end_ms"]) for f in safe] == [(f["id"], f["start_ms"], f["end_ms"]) for f in fragments]


def test_encrypted_evidence_round_trip():
    raw = [{"text": "9876"}]
    encrypted = privacy.encrypt_evidence("call-id", raw)
    assert "9876" not in encrypted
    assert privacy.decrypt_evidence("call-id", encrypted) == raw
