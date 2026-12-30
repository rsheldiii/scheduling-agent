from unittest.mock import AsyncMock

import pytest

from src import completion


@pytest.mark.parametrize("evidence,expected", [(["f1"], True), (["invented"], False), (["f3"], False), ([], False)])
async def test_completion_requires_real_recipient_evidence_and_reassembles_deltas(isolated_calls, monkeypatch, evidence, expected):
    extract = AsyncMock(return_value=completion.Completion(should_close=True, goodbye_already_spoken=True, evidence_ids=evidence))
    monkeypatch.setattr(completion, "extract", extract)
    fragments = [
        {"id": "f1", "speaker": "user", "text": "Book", "start_ms": 0, "end_ms": 50},
        {"id": "f2", "speaker": "user", "text": "ed. Goodbye.", "start_ms": 50, "end_ms": 200},
        {"id": "f3", "speaker": "assistant", "text": "Goodbye.", "start_ms": 300, "end_ms": 500},
    ]
    result = await completion.assess_completion({"goal": "Schedule"}, fragments)
    assert result.should_close is expected
    assert extract.call_args.args[2]["transcript"][0]["text"] == "Booked. Goodbye."
