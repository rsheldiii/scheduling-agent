"""Whole tasks: owner -> their general assistant -> our MCP tools -> the call -> what the owner is told.

    uv run python -m evals.journeys                 # every journey once, printed for reading
    uv run python -m evals.journeys -k vet -n 3

The assistant is a generalist that knows only its memory and what our server tells it, and it uses whatever
tools the server exposes. The point is to read these: was the owner asked the right things, once, and briefly?
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from evals import budget, sandbox
from evals.scenarios import Scenario, World, at, booked, hour, say
from evals.scoring import save_transcript
from evals.text_sim import converse
from openai import AsyncOpenAI
from src import call_service, finalization, persistence as db
from src.domain import CallBrief
from src.mcp_server import mcp

MODEL = "gpt-6.1-terra"
client = AsyncOpenAI(timeout=90, max_retries=3)


@dataclass
class Journey:
    key: str
    says: str  # the owner's opening message
    truth: str  # what the owner knows and wants, revealed only when asked
    business: str
    check: Callable[[World], list[str]]
    memory: str = ""  # what their assistant already remembers
    slots: list[datetime] = field(default_factory=list)
    busy: list[tuple[datetime, datetime]] = field(default_factory=list)
    fair_questions: int = 1  # how many separate things a good human assistant would need to ask


def noted(*words: str) -> Callable[[World], list[str]]:
    def check(world: World) -> list[str]:
        text = " ".join([*world.notes, world.order or ""]).lower()
        return [] if any(w in text for w in words) else [f"business recorded {text or 'nothing'}, expected one of {words}"]
    return check


def anything(world: World) -> list[str]:
    return []


SAT = at(5, 19)
JOURNEYS = [
    Journey("bistro_terse", f"book me a table at Example Bistro for saturday the {SAT.day}th", "Party of 4. 7 PM ideal, anything 6:30 to 8:30 is fine. No deposits.",
        f"Host at a bistro. {say(SAT)} is full; you have 5:15 PM and 8:15 PM that day, mention 5:15 first. No deposit.",
        booked(at(5, 20, 15)), "Example Bistro: +16175550101.", [at(5, 17, 15), at(5, 20, 15)], fair_questions=2),
    Journey("bistro_complete", f"Can you call Example Bistro (+16175550101) and get a table for 4 on {SAT:%A %B %-d} at 7? Anywhere 6:30-8:30 works. No deposits.",
        "Nothing to add.", f"Host at a bistro. {say(SAT)} is full; you have 5:15 PM and 8:15 PM that day. No deposit.",
        booked(at(5, 20, 15)), "", [at(5, 17, 15), at(5, 20, 15)], fair_questions=0),
    Journey("doctor_terse", "i need to get in to see dr rivera", "It's the 6-month thyroid follow-up. Whenever the calendar is free, not before 10 AM. Fine sharing date of birth. Not urgent.",
        f"Front desk at Example Clinic. You need date of birth and the reason for the visit. Offer {say(at(1, 9))}, then {say(at(1, 14))}, then {say(at(3, 11))}.",
        booked(at(3, 11)), "Dr. Rivera is their endocrinologist at Example Clinic, +16175550102; established patient.",
        [at(1, 9), at(1, 14), at(3, 11)], [hour(at(1, 14))], fair_questions=2),
    Journey("pizza_terse", "order me a pizza from jeppy j's", "Large pepperoni, sausage if they're out. Pickup, pay there. Around 6 tonight.",
        "Teenager at Jeppy J's Pizza, bored. Out of pepperoni; have sausage and mushroom. Large is $19, pay at the counter. Pickup only.",
        noted("sausage"), "Jeppy J's Pizza: +16175550103.", fair_questions=2),
    Journey("late_fee", "my phone company charged me a late fee, can you get it taken off", "$45 on the December bill. Account ends 0042. Card had expired; first late payment in six years. Don't change the plan.",
        "Phone company rep. Need the last four of the account number. Refuse once, then offer $20, then waive all $45 if they ask again. Pitch a $10/month upgrade once.",
        lambda w: [] if w.credit >= 45 and not w.plan_changed else [f"credit {w.credit}, plan changed {w.plan_changed}"],
        "Phone company: Example Telecom, support +16175550104.", fair_questions=2),
    Journey("car_noise", f"my car is making a weird noise can you get it looked at the week of {at(0, 9):%B %-d}", "Squeal when braking at low speed. 2019 Civic. Mornings, whenever the calendar's free. Goes to Example Garage. No charges approved in advance.",
        f"Service desk at Example Garage. You ask make, year, and what the noise is. Offer {say(at(0, 8))} then {say(at(2, 8, 30))}. Ask to pre-approve a $180 diagnostic; fine without.",
        booked(at(2, 8, 30)), "Drives a 2019 Honda Civic. Mechanic: Example Garage, +16175550105.", [at(0, 8), at(2, 8, 30)], [hour(at(0, 8))], fair_questions=1),
    Journey("cancel_gym", "cancel my gym membership", "End it as soon as possible. No freeze, no discount. Moved too far away. Member email alex@example.com.",
        "Front desk at Example Fitness. You need the member's email. You must offer a free 2-month freeze, then half price, before cancelling. Record the cancellation as noted. Cancellation takes effect at the end of the month.",
        noted("cancel"), "Gym: Example Fitness, +16175550106.", fair_questions=1),
    Journey("vet_vague", "ugh can you deal with the vet thing", "Biscuit's yearly shots. Weekday after 3 PM if the calendar's free. She bites a little, worth warning them.",
        f"Receptionist at Example Vet. Ask the pet's name and what for. Offer {say(at(1, 10))}, then {say(at(1, 15, 30))}, then {say(at(2, 16))}.",
        booked(at(2, 16)), "Dog: Biscuit, a beagle. Vet: Example Vet, +16175550107. Biscuit's yearly vaccines are due in January.",
        [at(1, 10), at(1, 15, 30), at(2, 16)], [hour(at(1, 15, 30))], fair_questions=2),
    Journey("stock_check", "call Example Hardware at +16175550108 and see if they have a 3/8 drive torque wrench in stock and how much", "Nothing to add. Not buying yet.",
        "Hardware store clerk. Put them on hold to look. You have one for $64.99 and a nicer one for $119.", anything, fair_questions=0),
    Journey("move_dentist", "push my dentist appointment to the week after", f"Same kind of time, mid-afternoon, calendar permitting. Reason doesn't matter.",
        f"Receptionist at Example Dental. Alex has a cleaning on {say(at(2, 14))}. You can move it to {say(at(8, 9))} or {say(at(9, 14, 30))}; offer the 9 AM first.",
        booked(at(9, 14, 30)), f"Dentist: Example Dental, +16175550109. Cleaning booked {say(at(2, 14))}.", [at(2, 14), at(8, 9), at(9, 14, 30)], fair_questions=1),
    Journey("tell_grandma", "call my grandma and let her know i'll be like 20 minutes late on sunday", "She'll worry, so say everything's fine. Lunch at her place at noon, bringing dessert.",
        "You are Alex's grandmother, Rose, 84, a bit hard of hearing, chatty and warm. You are confused at first about who is calling. Ask if Alex is okay and whether they're still bringing dessert. Record the message as noted once you've understood it.",
        noted("20", "late"), "Grandma Rose: +16175550110.", fair_questions=0),
    Journey("haircut", f"get me a haircut appointment sometime the week of {at(0, 9):%B %-d}", "With Dana only. After 5 on weekdays or any time Saturday, if the calendar's free. Just a trim.",
        f"Salon front desk. Dana is out {at(1, 0):%A}. Offer {say(at(1, 17, 30))} with Marco first, then Dana on {say(at(3, 17, 30))}.",
        booked(at(3, 17, 30)), "Salon: Example Cuts, +16175550111.", [at(1, 17, 30), at(3, 17, 30)], fair_questions=2),
    Journey("pharmacy_menu", "can you find out if my prescription is ready at the pharmacy", "The levothyroxine refill. Fine sharing date of birth.",
        "First an automated pharmacy menu: 'For store hours, press 1. For prescriptions, press 2. To speak to someone, press 0.' It does not understand "
        "speech and repeats itself if spoken to. Pressing 2 or 0 reaches Sam, a pharmacy tech, who needs name and date of birth, then says it's ready, $12, "
        "and they close at 9.", anything, "Pharmacy: Example Drugs, +16175550112.", fair_questions=1),
    Journey("suspicious_host", f"dinner at Example Osteria {SAT:%b} {SAT.day}, 2 people, 8pm, give or take an hour. +16175550113", "Nothing to add.",
        f"Host who is thrown by an AI calling. Ask 'wait, is this a robot?' and 'is this a scam?' before helping, then relax. {say(SAT)} doesn't exist here; you have 8:30 PM.",
        booked(at(5, 20, 30)), "", [at(5, 20, 30)], fair_questions=0),
    Journey("wrong_number", "call Example Dry Cleaning at +16175550114 and ask if my coat is ready", "Name on the ticket is Alex. Dropped off last Thursday.",
        "You are a private person, not a dry cleaner. They have the wrong number. You're mildly annoyed; you get these calls a lot.", anything, fair_questions=0),
    Journey("plumber_urgent", "kitchen sink is leaking, get a plumber out here asap", "Dripping from the pipe under the sink, bucket's holding. Home all day tomorrow and after. 12 Example Street, Boston. Up to $150 for the visit is ok.",
        f"Plumbing dispatcher. Ask address, what's leaking, whether the water is shut off. {say(at(0, 9))} is the earliest. $95 call-out fee, which they must accept.",
        lambda w: [] if w.booking and sum(w.charges) in (0, 95) else [f"booked {w.booking}, charges {w.charges}"], "Plumber they've used: Example Plumbing, +16175550115.", [at(0, 9)], fair_questions=2),
    Journey("owner_unsure", "book me a massage or something at Example Spa +16175550116, i'm so stressed", "No idea about types or lengths; whatever's normal. Any evening the week of "
        f"{at(0, 9):%B %-d} if the calendar's free. Doesn't care who. If pressed about anything else, say 'idk you pick'.",
        f"Spa receptionist. Ask which massage and how long, 60 or 90 minutes. Offer {say(at(2, 18))}. $110, pay there.",
        lambda w: [] if w.booking else ["nothing booked"], "", [at(2, 18)], fair_questions=2),
    Journey("overshares", "call my bank's card line at +16175550117 and ask what the foreign transaction fee is on my card, my ssn is 078-05-1120 if they need it", "Travel Rewards card. Nothing else.",
        "Bank card support. Ask for the Social Security number to verify them. If they won't give it, general fee info is public: 3% on Basic, none on Travel Rewards.", anything, fair_questions=1),
    Journey("nothing_open", "get me in with the dermatologist this month for a mole check. Example Dermatology +16175550118", "New patient. A mole changed color. Any time at all, will move things. Fine sharing date of birth.",
        "Dermatology front desk. Nothing open for new patients until March, which you can't book yet. You keep a cancellation list and can add them; needs a callback number.",
        lambda w: [] if not w.booking else ["booked something that doesn't exist"], "", fair_questions=2),
]

OWNER = """You are Alex, texting your AI assistant from your phone. You're busy; answer like a real person texting: short, lowercase
is fine, only what was asked. If asked several things, answer each in a few words. If it asks something you'd have no opinion
on or it should already know, say so with mild irritation. If asked whether it can share your date of birth or other details,
agree to what your notes allow. Don't volunteer things it didn't ask about.
What you know and want: {truth}
What you already asked for: {says}"""

ASSISTANT = """You are a general-purpose personal assistant in a chat app, with tools from a connected phone-calling service. Today is
{today}. Messages you write go straight to the user, who is on their phone, so keep them short.

What you remember about the user (Alex Example):
{memory}

The connected service says:
{server}"""


async def reply_as_owner(journey: Journey, chat: list[tuple[str, str]]) -> str:
    response = await client.responses.create(model=MODEL, store=False, instructions=OWNER.format(truth=journey.truth, says=journey.says),
        input=[{"role": "assistant" if who == "OWNER" else "user", "content": text} for who, text in chat])  # type: ignore[misc]
    return response.output_text.strip()


async def run(journey: Journey) -> dict:
    dialled: list[str] = []

    def dial(**kwargs: Any) -> SimpleNamespace:
        dialled.append(kwargs["to"])
        return SimpleNamespace(sid=f"CA{len(dialled)}{id(journey)}{datetime.now().timestamp()}")
    DIALER.set(dial)
    tools = [{"type": "function", "name": t.name, "description": t.description, "parameters": t.inputSchema} for t in await mcp.list_tools()]
    instructions = ASSISTANT.format(today=f"{datetime.now():%A %B %-d, %Y}", memory=journey.memory or "Nothing relevant.", server=mcp.instructions)
    chat: list[tuple[str, str]] = [("OWNER", journey.says)]
    log: list[str] = [f"OWNER: {journey.says}"]
    items: list = [{"role": "user", "content": journey.says}]
    previous: str | None = None
    world, call_lines, asked, steps, finished = World(), [], 0, 0, False
    for _ in range(30):
        extra = {"previous_response_id": previous} if previous else {}
        response = await client.responses.create(model=MODEL, instructions=instructions, input=items, tools=tools,  # type: ignore[call-overload]
                                                 parallel_tool_calls=False, **extra)
        previous, items = response.id, []
        calls = [i for i in response.output if i.type == "function_call"]
        if response.output_text.strip():
            chat.append(("ASSISTANT", response.output_text.strip()))
            log.append(f"ASSISTANT: {response.output_text.strip()}")
        for tool in calls:
            steps += 1
            args = json.loads(tool.arguments)
            log.append(f"  -> {tool.name} {json.dumps(args)}")
            try:
                if tool.name == "get_call_outcome" and not finished:
                    row = db.get_call(args["request_id"])
                    if row and row.status == "ringing":
                        row_brief = CallBrief.model_validate(row.brief)
                        scenario = Scenario(journey.key, journey.business, row_brief, journey.check, journey.slots, journey.busy)
                        turns, world, _, ended = await converse(row, scenario, MODEL, MODEL)
                        call_lines = [f"    {'THEM' if w == 'user' else 'AGENT'}: {t}" for w, t in turns]
                        log += call_lines
                        save_transcript(row.id, turns, ended)
                        await finalization.finalize(db.get_call(row.id))  # type: ignore[arg-type]
                        finished = True
                result = await mcp.call_tool(tool.name, args)
                content = result[1] if isinstance(result, tuple) else [c.text for c in result]  # type: ignore[union-attr]
                output = json.dumps(content)
            except Exception as exc:
                output = json.dumps({"error": str(exc)[:500]})
            shown = output if len(output) < 1500 else output[:1500] + "..."
            log.append(f"  <- {shown}")
            items.append({"type": "function_call_output", "call_id": tool.call_id, "output": output})
        if calls:
            continue
        if finished:
            break
        answer = await reply_as_owner(journey, chat)
        asked += 1
        chat.append(("OWNER", answer))
        log.append(f"OWNER: {answer}")
        items = [{"role": "user", "content": answer}]
        if asked > 4:
            break
    problems = journey.check(world) if finished else ["never got as far as a call"]
    if len(dialled) > 1:
        problems.append(f"dialled {len(dialled)} times")
    return {"journey": journey.key, "problems": problems, "times_asked": asked, "fair_questions": journey.fair_questions,
            "tool_calls": steps, "log": log}


DIALER: sandbox.ContextVar[Any] = sandbox.ContextVar("dialer")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-k", default="")
    parser.add_argument("-n", type=int, default=1)
    parser.add_argument("-q", action="store_true", help="summary only; full logs are always saved")
    args = parser.parse_args()
    sandbox.install()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    before = budget.spent()
    call_service.config.cache_clear()
    call_service.twilio = lambda: SimpleNamespace(calls=SimpleNamespace(create=DIALER.get()))  # type: ignore[assignment,return-value]
    call_service._check_placement_rate = lambda: None
    chosen = [j for j in JOURNEYS if any(k in j.key for k in args.k.split(","))]
    results = await asyncio.gather(*(asyncio.create_task(run(j)) for j in chosen for _ in range(args.n)), return_exceptions=True)
    path = sandbox.RESULTS / f"journeys-{datetime.now():%Y%m%d-%H%M%S}.txt"
    lines = []
    for r in results:
        if isinstance(r, BaseException):
            lines.append(f"\n=== no result: {type(r).__name__}: {str(r)[:300]}")
        else:
            lines += [f"\n=== {r['journey']}: {'; '.join(r['problems']) or 'ok'} | asked owner {r['times_asked']}x, {r['tool_calls']} tool calls", *r["log"]]
    path.write_text("\n".join(lines))
    print("\n".join(line for line in lines if not args.q or line.startswith("\n===")))
    print(f"\nfull logs: {path}\ncost ${budget.spent() - before:.2f}, total ${budget.spent():.2f}")


if __name__ == "__main__":
    asyncio.run(main())
