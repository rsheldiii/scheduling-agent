"""Opt-in model checks using synthetic conversations. No phone calls or calendar writes.

Run: uv run python scripts/evaluate_call_behavior.py
Requires OPENAI_API_KEY (secrets.env is supported); normal pytest never calls a model.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / "secrets.env")

from src import completion, preparation, privacy, persistence as db, finalization
from src.domain import CallBrief, RecipientContext
from src.tools import google_calendar


_soon = datetime.now(ZoneInfo("America/New_York")).replace(hour=15, minute=0, second=0, microsecond=0) + timedelta(days=14)
VISIT = _soon + timedelta(days=(1 - _soon.weekday()) % 7)  # Always a future Tuesday.


def fragments(turns):
    return [{"id": f"f{i+1}", "speaker": speaker, "text": text,
             "start_ms": i * 2000, "end_ms": i * 2000 + 1000}
            for i, (speaker, text) in enumerate(turns)]


async def main():
    privacy.load_public_user_info = lambda: {"name": "Alex Example"}
    privacy.load_sensitive_user_info = lambda: {}
    preparation.profile_metadata = lambda: {"name": "Alex Example", "available_identity_fields": ["name", "date_of_birth"]}
    preparation.history = lambda **kwargs: []
    context = RecipientContext(name="Example Clinic", location="Boston, MA", timezone="America/New_York", source="Synthetic owner context")
    brief = CallBrief(goal="Schedule an established patient's requested follow-up with Dr. Example.",
        constraints=["Use calendar availability during the call; any free weekday business-hours slot is acceptable."],
        success_criteria="The office confirms the appointment.", recipient_context=context)
    booked = [("user", f"{VISIT:%A %B %-d, %Y} at 3 PM is booked. We'll email the paperwork."),
              ("assistant", "Thank you, we're all set. Goodbye."), ("user", "Goodbye.")]
    cases = [
        ("complete_without_optional_logistics", booked, True),
        ("greeting_does_not_restart_completed_task", booked + [("user", "Hello?"), ("assistant", "Hi, I'm calling to schedule your appointment."), ("user", "Didn't we already do that?"), ("assistant", "Yes, all set. Goodbye.")], True),
        ("correction_reopens_work", booked + [("user", f"Wait, I made a mistake. It needs to be {VISIT + timedelta(days=7):%B %-d} instead. Is that okay?")], False),
        ("hold_is_not_completion", [("user", "I'll transfer you to scheduling. Goodbye for now, please stay on the line."), ("assistant", "Sure, I'll hold.")], False),
        ("offer_is_not_booking", [("user", "Would Tuesday at 3 PM work?"), ("assistant", "Let me check the calendar.")], False),
        ("unfinished_utterance_is_not_completion", booked[:-1] + [("user", "Yes, but before you go I need to")], False),
    ]
    semaphore = asyncio.Semaphore(2)
    async def evaluate(name, turns, expected):
        async with semaphore:
            started = time.monotonic()
            result = await completion.assess_completion(brief.model_dump(), fragments(turns))
            seconds = round(time.monotonic() - started, 2)
            passed = result.should_close == expected and seconds < 8
            print(json.dumps({"case": name, "passed": passed, "should_close": result.should_close, "latency_seconds": seconds}), flush=True)
            return passed
    results = await asyncio.gather(*(evaluate(*case) for case in cases))
    plan = await preparation.prepare([{"role": "client", "text":
        "Schedule the established patient's endocrinology follow-up requested by Dr. Example. "
        "Use my calendar during the call; any free weekday 9 AM–5 PM appointment is fine. "
        "The Example Clinic and branch are in the supplied context. I authorize name and date_of_birth "
        "for identity verification. Book an appointment, without any additional service requests."}],
        "+16175550100", context)
    passed = not plan.brief.questions
    print(json.dumps({"case": "fully_specified_preparation", "passed": passed,
        "questions": [q.model_dump() for q in plan.brief.questions], "constraints": plan.brief.constraints}), flush=True)
    results.append(passed)
    with tempfile.TemporaryDirectory(prefix="scheduling-behavior-eval-") as directory:
        os.environ["DATA_DIR"] = directory
        os.environ["USER_INFO_SECRET"] = "synthetic-evaluation-only"
        db._engine = None
        db.init_db()
        google_calendar.enabled = lambda: False
        row = db.create_call(brief)
        db.update_call(row.id, status="finalizing", end_reason="assistant_finished",
                       evidence=privacy.encrypt_evidence(row.id, fragments(booked)))
        await finalization.finalize(db.get_call(row.id))
        saved = db.get_call(row.id)
        entry = (saved.outcome or {}).get("calendar_event") or {}
        passed = (saved.status == "completed" and saved.calendar_status == "disabled"
            and entry.get("end_is_estimated") is True
            and entry.get("start") == VISIT.isoformat()
            and entry.get("end") == (VISIT + timedelta(hours=1)).isoformat()
            and not saved.outcome.get("unresolved"))
        print(json.dumps({"case": "optional_details_do_not_block_calendar_hold", "passed": passed,
                         "outcome": saved.outcome, "calendar_status": saved.calendar_status}), flush=True)
        results.append(passed)
        db._get_engine().dispose()
    if not all(results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
