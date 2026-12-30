import json
import pytest

from sqlalchemy import text
from src.domain import CallBrief


@pytest.mark.parametrize("answers", [None, "null", "{}", '{"What time?":"Afternoon"}'])
def test_legacy_migration_is_additive_idempotent_and_keeps_unknown_number(isolated_calls, answers):
    db = isolated_calls
    with db._get_engine().begin() as connection:
        connection.execute(text('CREATE TABLE request (request_id TEXT PRIMARY KEY, scenario TEXT, user_prompt TEXT, call_instructions TEXT, questions JSON, answers JSON, status TEXT, call_sid TEXT, summary TEXT, created_at TEXT, updated_at TEXT)'))
        connection.execute(text('INSERT INTO request VALUES (:id, :scenario, :prompt, :instructions, :questions, :answers, :status, :sid, :summary, :date, :date)'),
            {"id": "legacy-1", "scenario": "custom", "prompt": "Call the hospital", "instructions": "", "questions": json.dumps(["What time?"]),
             "status": "in_progress", "sid": "CAlegacy", "summary": "Identity 9876", "date": db.now(), "answers": answers})
        connection.execute(text('CREATE TABLE memoryentry (id INTEGER PRIMARY KEY, content TEXT, created_at TEXT)'))
        connection.execute(text('INSERT INTO memoryentry VALUES (1, :content, :date)'), {"content": "Hospital expects a callback", "date": db.now()})
    db.init_db()
    db.init_db()
    row = db.get_call("legacy-1")
    assert row.status == "needs_reconciliation" and row.counterparty_number is None
    assert row.summary == "Identity [redacted]"
    assert CallBrief.model_validate(row.brief).questions[0].id == "q1"
    assert row.brief["answers"] == ({"q1": "Afternoon"} if answers and "Afternoon" in answers else {})
    assert db.get_call("legacy-memory-1").summary == "Hospital expects a callback"
    with db._get_engine().connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM request")).scalar() == 1
        assert connection.execute(text("SELECT count(*) FROM callrecord")).scalar() == 2
