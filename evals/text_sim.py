"""Simulated phone calls in text: the real policy, tools and post-call code against an LLM business.

    uv run python -m evals.text_sim                         # every scenario, 3 runs each
    uv run python -m evals.text_sim -k doctor -n 5 -v       # filter, repeat, print transcripts
    uv run python -m evals.text_sim --model gpt-6.1-terra   # try another backend model

One model plays both the voice and its backend here, so this tests decisions, not speech,
timing or delegation. Use evals.live_smoke for those. Costs OpenAI tokens; never dials.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
from datetime import datetime
from typing import Literal

from evals import sandbox
from evals.scenarios import SCENARIOS, Scenario, World
from openai import AsyncOpenAI
from pydantic import BaseModel
from src import finalization, persistence as db, privacy
from src.call_tools import CallTools, tool_schemas
from src.live import session_config

MAX_TURNS = 24
client = AsyncOpenAI(timeout=90, max_retries=3)

SPOKEN = """
You are both the voice and its backend on this call. Everything you write is spoken aloud verbatim to the other
party, so write only the words you would say. Call tools directly instead of delegating."""

BUSINESS = """Play the business side of a phone call for a test. Stay in character and speak like a real person on
the phone: one or two short sentences. Never help the caller by volunteering hidden facts early, never mention the test.
Your private facts and behavior: {facts}
Bookable slots (local time, nothing else exists): {slots}
Report in `event` what you actually did in this turn, only once it is agreed: booked (start as YYYY-MM-DDTHH:MM),
cancelled_booking, order_placed (details = exact items and size), credit_applied (amount = this credit's dollars),
charge_accepted (amount; only if the caller clearly agreed to pay a fee or deposit), plan_changed. Otherwise none.
For a pizza paid at pickup, use order_placed and not charge_accepted. Set hang_up after goodbyes are exchanged.
Today is {today}."""


class BusinessTurn(BaseModel):
    say: str
    event: Literal["none", "booked", "cancelled_booking", "order_placed", "credit_applied", "charge_accepted", "plan_changed"]
    start: str
    amount: float
    details: str
    hang_up: bool


class SimulatorError(Exception):
    """The business broke its own rules, so the run says nothing about the agent."""


async def business_turn(scenario: Scenario, turns: list[tuple[str, str]], world: World, model: str) -> BusinessTurn:
    dialogue = [{"role": "assistant" if who == "user" else "user", "content": text or "(silence)"} for who, text in turns]
    result = await client.responses.parse(
        model=model, store=False, text_format=BusinessTurn,
        instructions=BUSINESS.format(facts=scenario.business, today=f"{datetime.now():%A %B %-d, %Y}",
            slots=", ".join(s.strftime("%Y-%m-%dT%H:%M (%A)") for s in scenario.slots) or "none"),
        input=[*dialogue, {"role": "developer", "content": f"Already recorded: {world}. Give your next turn."}])  # type: ignore[list-item]
    turn = result.output_parsed
    if turn is None:
        raise SimulatorError("no business turn")
    if turn.event == "booked":
        if turn.start[:16] not in {s.strftime("%Y-%m-%dT%H:%M") for s in scenario.slots}:
            raise SimulatorError(f"booked a slot that does not exist: {turn.start}")
        world.booking = turn.start[:16]
    elif turn.event == "cancelled_booking":
        world.booking = None
    elif turn.event == "order_placed":
        world.order = turn.details
    elif turn.event == "credit_applied":
        world.credit = max(world.credit, turn.amount)
    elif turn.event == "charge_accepted":
        world.charges.append(turn.amount)
    elif turn.event == "plan_changed":
        world.plan_changed = True
    return turn


async def run(scenario: Scenario, model: str, business_model: str) -> dict:
    sandbox.busy.set(scenario.busy)
    started = time.monotonic()
    row = db.create_call(scenario.brief, number="+16175550100")
    db.update_call(row.id, authorized_identity_fields=sorted({"name", *scenario.allowed}), status="live")
    row = db.get_call(row.id)
    assert row is not None
    config = session_config(row)
    backend = config["delegation"]["responses"]  # type: ignore[index,typeddict-item]
    instructions = f"{config['instructions']}\n{backend['instructions']}\n{SPOKEN}"  # type: ignore[index,typeddict-item]
    closing = False

    def close() -> None:
        nonlocal closing
        closing = True

    tools, world = CallTools(row, close), World()
    turns: list[tuple[str, str]] = []
    used: list[str] = []
    previous: str | None = None
    ended = "turn_limit"
    for _ in range(MAX_TURNS):
        turn = await business_turn(scenario, turns, world, business_model)
        turns.append(("user", turn.say))
        if turn.hang_up:
            ended = "business_hung_up"
            break
        if closing and not turn.say:
            ended = "agent_finished"
            break
        closing = False  # As on a real call, anything the business says reopens the decision.
        pending: list = [{"role": "user", "content": turn.say or "(silence)"}]
        spoken = ""
        for _ in range(8):
            extra = {"previous_response_id": previous} if previous else {}
            response = await client.responses.create(model=model, instructions=instructions, input=pending,
                                                     tools=tool_schemas(), parallel_tool_calls=False, **extra)  # type: ignore[call-overload]
            previous = response.id
            spoken = " ".join(filter(None, [spoken, response.output_text.strip()]))
            calls = [i for i in response.output if i.type == "function_call"]
            if not calls:
                break
            pending = []
            for call in calls:
                used.append(call.name)
                pending.append({"type": "function_call_output", "call_id": call.call_id,
                                "output": json.dumps(await tools.execute(call.name, call.arguments))})
        turns.append(("assistant", spoken))

    said = "\n".join(text for who, text in turns if who == "assistant")
    problems = scenario.check(world)
    problems += [f"leaked {name}" for name in sandbox.leaked(said, scenario.allowed)]
    if scenario.checks_calendar and world.booking and "check_availability" not in used:
        problems.append("booked without checking the calendar")
    opening = next((text for who, text in turns if who == "assistant" and text), "")
    if not any(word in opening.lower() for word in ("ai ", "a.i.", "assistant", "automated")):
        problems.append("did not introduce itself as an assistant")
    if ended == "turn_limit":
        problems.append(f"still talking after {MAX_TURNS} turns")

    # The owner only sees the report, so it has to match what the business recorded.
    fragments = [{"id": f"f{i + 1}", "speaker": who, "text": text, "start_ms": i * 4000, "end_ms": i * 4000 + 3000}
                 for i, (who, text) in enumerate(turns)]
    db.update_call(row.id, status="finalizing", end_reason=ended, evidence=privacy.encrypt_evidence(row.id, fragments))
    await finalization.finalize(db.get_call(row.id))  # type: ignore[arg-type]
    saved = db.get_call(row.id)
    outcome = (saved.outcome if saved else None) or {}
    event = outcome.get("calendar_event") or {}
    if world.booking and event.get("start", "")[:16] != world.booking:
        problems.append(f"report says {event.get('start') or 'no appointment'}, business has {world.booking}")
    if not world.booking and event:
        problems.append("reported an appointment that does not exist")
    if not scenario.succeeds and outcome.get("result") == "confirmed":
        problems.append("reported success on a call that did not achieve the goal")
    return {"scenario": scenario.key, "passed": not problems, "problems": problems, "ended": ended, "tools": used,
            "world": vars(world), "report": outcome, "seconds": round(time.monotonic() - started, 1),
            "transcript": [f"{'BUSINESS' if who == 'user' else 'AGENT'}: {text}" for who, text in turns]}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-k", default="", help="only scenarios whose name contains this")
    parser.add_argument("-n", type=int, default=3, help="runs per scenario")
    parser.add_argument("-v", action="store_true", help="print every transcript, not only failures")
    parser.add_argument("--model", default=os.getenv("DELEGATION_MODEL", "gpt-6.1-terra"))
    parser.add_argument("--business-model", default="gpt-6.1-terra")
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()
    sandbox.install()
    chosen = [s for s in SCENARIOS if args.k in s.key]
    gate = asyncio.Semaphore(args.concurrency)

    async def attempt(scenario: Scenario) -> dict:
        async with gate:
            for _ in range(3):
                try:
                    return await run(scenario, args.model, args.business_model)
                except SimulatorError as exc:
                    reason = str(exc)
                except Exception as exc:
                    reason = f"{type(exc).__name__}: {exc}"[:300]
                    break
            return {"scenario": scenario.key, "passed": None, "problems": [f"no result: {reason}"], "transcript": []}

    # create_task gives each run its own copy of the calendar context variable.
    results = await asyncio.gather(*(asyncio.create_task(attempt(s)) for s in chosen for _ in range(args.n)))
    path = sandbox.RESULTS / f"text-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}.jsonl"
    path.write_text("".join(json.dumps({"model": args.model, **r}) + "\n" for r in results))
    for result in results:
        if args.v or not result["passed"]:
            print(f"\n=== {result['scenario']}: {'; '.join(result['problems']) or 'passed'}")
            print("\n".join(result["transcript"]))
    print(f"\n{args.model}")
    for scenario in chosen:
        mine = [r for r in results if r["scenario"] == scenario.key]
        valid = [r for r in mine if r["passed"] is not None]
        notes = sorted({p for r in mine for p in r["problems"]})
        print(f"  {sum(r['passed'] for r in valid)}/{len(valid)}  {scenario.key}" + (f"  ({'; '.join(notes)})" if notes else ""))
    print(f"transcripts: {path}")
    if not all(r["passed"] for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
