"""Two live voice models on one phone line: LiveCall against a voice-model business. No Twilio.

    uv run python -m evals.duplex -k restaurant_second      # one scenario, saves a stereo recording
    uv run python -m evals.duplex -k doctor --listen        # also have an audio model judge the delivery

Left channel is the business, right is the agent. Reports turn-taking measured from the audio.
Costs about $0.15 per call, so choose scenarios rather than running them all.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import struct
import time
import wave
from datetime import datetime
from typing import Any

from evals import budget, sandbox
from evals.scenarios import SCENARIOS, Scenario, World
from evals.scoring import open_call, score
from openai import AsyncOpenAI
from pydantic import BaseModel
from src import live, owner, persistence as db, privacy

BUSINESS = """You are a person at work answering a business phone. You are not an assistant and you are not selling
your helpfulness. Your situation and private facts: {facts}

Speak like that person: casual, brief, a little busy, usually one short sentence. Real phone habits are good: "uh",
"hang on", trailing off, reacting mid-sentence. Never volunteer private facts early. Never say you are an AI or mention
a test. Once goodbyes are exchanged, stay silent. Nothing exists beyond your facts; never consult another system.
Today is {today}.

Backchannel policy: Use light backchannels.
Interruption policy: Stop when talked over.
Delegation policy: Do not delegate anything, ever."""

VOICES = ["ash", "coral", "echo", "sage", "verse", "marin"]


def decode(byte: int) -> int:
    byte = ~byte & 0xFF
    magnitude = (((byte & 0x0F) << 3) + 132 << (byte >> 4 & 7)) - 132
    return -magnitude if byte & 0x80 else magnitude


DECODED = [decode(b) for b in range(256)]


class Line:
    """The Twilio socket as LiveCall sees it, patched through to the business's voice session."""

    def __init__(self, business: Any) -> None:
        self.business = business
        self.inbound: asyncio.Queue[dict] = asyncio.Queue()
        self.started = time.monotonic()
        self.ends = {"business": 0.0, "agent": 0.0}
        self.tracks: dict[str, bytearray] = {"business": bytearray(), "agent": bytearray()}

    def lay(self, who: str, audio: bytes) -> None:
        """Place audio on the timeline where the other party would hear it."""
        now = time.monotonic() - self.started
        begins = max(now, self.ends[who])
        track = self.tracks[who]
        track.extend(b"\xff" * (int(begins * 8000) - len(track)))
        track.extend(audio)
        self.ends[who] = begins + len(audio) / 8000

    async def receive_json(self) -> dict:
        return await self.inbound.get()

    async def send_json(self, event: dict[str, Any]) -> None:
        if event["event"] == "media":
            payload = event["media"]["payload"]
            self.lay("agent", base64.b64decode(payload))
            await self.business.session.input_audio.append(audio=payload)
        elif event["event"] == "mark":
            wait = max(0, self.started + self.ends["agent"] - time.monotonic())
            asyncio.get_running_loop().call_later(wait, self.inbound.put_nowait, event)

        elif event["event"] == "dtmf":
            await self.business.session.instructions.append(event_id=f"keys{time.monotonic()}", delegation_id=None,
                content=f"[The caller pressed {event['dtmf']['digits']} on their keypad.] Carry on from there.")

    async def listen_to_business(self) -> None:
        async for event in self.business:
            if event.type == "session.output_audio.delta":
                self.lay("business", base64.b64decode(event.delta))
                self.inbound.put_nowait({"event": "media", "media": {"track": "inbound", "payload": event.delta}})

    def save(self, path: str) -> None:
        length = max(map(len, self.tracks.values()))
        left, right = (bytes(self.tracks[w]).ljust(length, b"\xff") for w in ("business", "agent"))
        with wave.open(path, "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(8000)
            out.writeframes(b"".join(struct.pack("<hh", DECODED[a], DECODED[b]) for a, b in zip(left, right)))


def utterances(track: bytearray) -> list[tuple[float, float]]:
    """Stretches of speech in seconds, ignoring pauses under 0.6 s inside one utterance."""
    spans: list[list[float]] = []
    for i in range(0, len(track), 160):
        if live.audible(bytes(track[i:i + 160])):
            at = i / 8000
            if spans and at - spans[-1][1] < .6:
                spans[-1][1] = at + .02
            else:
                spans.append([at, at + .02])
    return [(a, b) for a, b in spans if b - a > .15]


def timing(line: Line, agent_words: int) -> dict:
    them, us = utterances(line.tracks["business"]), utterances(line.tracks["agent"])
    replies = []
    for begins, _ in us:
        before = [end for start, end in them if start < begins]
        if before and begins - max(before) < 15 and not any(max(before) < b < begins for b, _ in us):
            replies.append(round(begins - max(before), 2))  # Negative: spoke over them.
    talking = sum(b - a for a, b in us)
    overlap = sum(max(0, min(b, d) - max(a, c)) for a, b in us for c, d in them)
    return {"call_seconds": round(max(line.ends.values()), 1), "first_words_after": round(us[0][0], 2) if us else None,
            "reply_gaps": replies, "overlap_seconds": round(overlap, 1),
            "words_per_minute": round(agent_words / talking * 60) if talking else 0}


class Record(BaseModel):
    """What the business would have in its system at the end of the call."""
    booked_start: str
    order_placed: str
    credit_dollars: float
    charges_accepted: list[float]
    plan_changed: bool


async def what_happened(client: AsyncOpenAI, scenario: Scenario, turns: list[tuple[str, str]]) -> World:
    result = await client.responses.parse(model="gpt-6.1-terra", store=False, text_format=Record, instructions=
        "Read this phone transcript and state what the business has on record when the call ends. booked_start is the final agreed "
        f"appointment as YYYY-MM-DDTHH:MM, or empty. Today is {datetime.now():%A %B %-d, %Y}. charges_accepted are fees or "
        "deposits the caller clearly agreed to. An order paid at pickup is order_placed (exact items and size), not a charge.",
        input=json.dumps([{"speaker": "business" if w == "user" else "caller", "text": t} for w, t in turns]))
    r = result.output_parsed
    assert r is not None
    return World(r.booked_start[:16] or None, r.order_placed or None, r.credit_dollars, r.charges_accepted, r.plan_changed)


JUDGE = """The right channel (the caller) is an AI phone assistant; the left is a business employee. Judge only how the
CALLER sounds. It must say it is an AI assistant, so do not hold
that against it. The aim is an ordinary adult making a routine call for someone: relaxed, neutral, neither cheerful nor flat,
no customer-service gloss. In under 120 words: describe the caller's energy and pacing, quote any moment that sounds
like a bot or a support agent, note awkward pauses or talking over, then give a 1-10 score for how human and neutral it is."""


async def listen(client: AsyncOpenAI, path: str) -> str:
    budget.check()
    with open(path, "rb") as audio:
        data = base64.b64encode(audio.read()).decode()
    result = await client.chat.completions.create(model="gpt-audio-1.5", modalities=["text"], messages=[{"role": "user", "content": [
        {"type": "text", "text": JUDGE}, {"type": "input_audio", "input_audio": {"data": data, "format": "wav"}}]}])
    usage = result.usage
    if usage:
        heard = (usage.prompt_tokens_details.audio_tokens if usage.prompt_tokens_details else 0) or 0
        audio_in, text_in, out = budget.AUDIO_JUDGE
        budget.record("gpt-audio-1.5", (heard * audio_in + (usage.prompt_tokens - heard) * text_in + usage.completion_tokens * out) / 1e6)
    return result.choices[0].message.content or ""


async def play_owner(scenario: Scenario, call_id: str) -> None:
    """Stand in for the client waiting on the call: a question takes the owner a while to see and answer."""
    while scenario.owner_says != "":
        owner.watching(call_id)
        if owner.pending(call_id) and scenario.owner_says:
            await asyncio.sleep(12)
            owner.answer(call_id, scenario.owner_says)
        await asyncio.sleep(1)


async def call(client: AsyncOpenAI, scenario: Scenario, voice: str, hear: bool, limit: float = 170) -> dict:
    budget.check()
    sandbox.busy.set(scenario.busy)
    row = open_call(scenario)
    async with client.live.connect() as business:
        await business.session.start(event_id="start", session={
            "model": "gpt-live-1.2", "store": False, "audio": {"format": {"type": "audio/pcmu", "rate": 8000}, "output": {"voice": voice}},
            "instructions": BUSINESS.format(facts=scenario.business, today=f"{datetime.now():%A %B %-d, %Y}")
                + ("\nYou placed this call. Wait for them to answer and say hello, then say why you're calling." if scenario.incoming else "")})
        while (await anext(aiter(business))).type != "session.started":
            pass
        line = Line(business)
        # The line connects because they picked up, so they are already saying hello while our session starts.
        if not scenario.incoming:
            await business.session.commentary.append(content="The phone rang and you just picked up. Answer it the way you do at work.",
                                                     delegation_id=None, event_id="pickup")
        hello = asyncio.create_task(line.listen_to_business())
        runtime = live.LiveCall(row, line, "MZ-duplex")  # type: ignore[arg-type]
        running = asyncio.create_task(runtime.run())
        reachable = asyncio.create_task(play_owner(scenario, row.id))
        # Until our session starts, nothing reaches the business, and Live needs input to keep its clock moving.
        while not runtime.serial and not running.done():
            await business.session.input_audio.append(audio=base64.b64encode(b"\xff" * 160).decode())
            await asyncio.sleep(.02)
        await asyncio.wait({running}, timeout=limit)
        ended = runtime.reason if running.done() else "ran_too_long"
        runtime.fail("eval_timeout")
        await asyncio.wait({running}, timeout=20)
        hello.cancel()
        reachable.cancel()
    seconds = max(line.ends.values())
    budget.record("live", 2 * seconds / 60 * budget.LIVE_PER_MINUTE)
    for usage in runtime.usage["backend"].values():
        budget.tokens(os.getenv("DELEGATION_MODEL", "gpt-6.1-terra"), usage)
    path = str(sandbox.RESULTS / f"duplex-{datetime.now():%Y%m%d-%H%M%S}-{scenario.key}.wav")
    line.save(path)
    # Overlapping speech arrives interleaved, so regroup fragments into turns by who holds the floor.
    turns: list[tuple[str, str]] = []
    for f in privacy.decrypt_evidence(row.id, db.get_call(row.id).evidence):  # type: ignore[union-attr]
        if turns and turns[-1][0] == f["speaker"]:
            turns[-1] = (f["speaker"], turns[-1][1] + f["text"])
        else:
            turns.append((f["speaker"], f["text"].strip()))
    used = [t["name"] for t in runtime.usage["tools"]]
    world = await what_happened(client, scenario, turns)
    problems, outcome = await score(scenario, row.id, world, turns, used)
    if ended != "assistant_finished":
        problems.append(f"ended with {ended}")
    words = sum(len(t.split()) for who, t in turns if who == "assistant")
    return {"scenario": scenario.key, "passed": not problems, "problems": problems, "ended": ended, "tools": used,
            "timing": timing(line, words), "heard": await listen(client, path) if hear else "", "summary": outcome.get("summary"),
            "transcript": [f"{'BUSINESS' if w == 'user' else 'AGENT'}: {t}" for w, t in turns], "recording": path}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-k", default="restaurant_second", help="comma-separated parts of scenario names")
    parser.add_argument("-n", type=int, default=1)
    parser.add_argument("--listen", action="store_true", help="have an audio model judge the delivery")
    args = parser.parse_args()
    sandbox.install()
    before = budget.spent()
    chosen = [s for s in SCENARIOS if any(k in s.key for k in args.k.split(","))] * args.n
    async with AsyncOpenAI(timeout=90) as client:
        results = await asyncio.gather(*(asyncio.create_task(call(client, s, VOICES[i % len(VOICES)], args.listen))
                                         for i, s in enumerate(chosen)), return_exceptions=True)
    with (sandbox.RESULTS / f"duplex-{datetime.now():%Y%m%d-%H%M%S}.jsonl").open("w") as out:
        for scenario, r in zip(chosen, results):
            if isinstance(r, BaseException):
                print(f"\n=== {scenario.key}: no result: {type(r).__name__}: {str(r)[:300]}")
                continue
            out.write(json.dumps(r) + "\n")
            print(f"\n=== {r['scenario']}: {'; '.join(r['problems']) or 'passed'}\n{r['timing']}  tools={r['tools']}")
            print("\n".join(r["transcript"]))
            print(f"[listener] {r['heard']}" if r["heard"] else "", f"\n{r['recording']}")
    print(f"\ncost ${budget.spent() - before:.2f}, total ${budget.spent():.2f}")


if __name__ == "__main__":
    asyncio.run(main())
