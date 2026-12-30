"""Pipe real speech into the live voice model through LiveCall, with no Twilio.

    uv run python -m evals.live_smoke                                  # configured LIVE_MODEL
    uv run python -m evals.live_smoke --live-model gpt-live-1 gpt-live-1.2   # compare, in parallel

A fake Twilio socket speaks a scripted restaurant host at 8 kHz mu-law and acknowledges playback
in real time. Checks that the voice model hears, answers, hangs up, and that the report is right.
Saves a recording of both sides to listen to. Costs about a minute of live audio per model.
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

from evals import sandbox
from evals.scenarios import at, brief
from openai import AsyncOpenAI
from src import finalization, live, persistence as db, privacy

MODELS: dict[str, str] = {}  # Call ID to voice model, so models can run side by side.
FRAME = 160  # 20 ms at 8 kHz
TABLE = at(5, 19)
LINES = ["Example Bistro, how can I help you?",
         "Sure, for what day and time, and how many people?",
         f"Okay, a table for four on {TABLE:%A, %B %-d} at seven P M. That's open. What name should I put it under?",
         "Great, you're all booked. See you then!",
         "Bye bye."]


def encode(sample: int) -> int:
    """One 16-bit sample to G.711 mu-law."""
    sign, magnitude = (0x80, -sample) if sample < 0 else (0, sample)
    magnitude = min(magnitude, 32635) + 132
    exponent = magnitude.bit_length() - 8
    return ~(sign | exponent << 4 | magnitude >> (exponent + 3) & 0x0F) & 0xFF


def decode(byte: int) -> int:
    byte = ~byte & 0xFF
    magnitude = (((byte & 0x0F) << 3) + 132 << (byte >> 4 & 7)) - 132
    return -magnitude if byte & 0x80 else magnitude


async def speech(client: AsyncOpenAI, text: str) -> bytes:
    audio = await client.audio.speech.create(model="gpt-4o-mini-tts", voice="ash", input=text, response_format="pcm")
    pcm = audio.content[:len(audio.content) // 6 * 6]
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    # 24 kHz to 8 kHz; averaging is a crude low-pass, which suits a phone line.
    return bytes(encode(sum(samples[i:i + 3]) // 3) for i in range(0, len(samples), 3))


class Phone:
    """The Twilio side of a media stream, with a real-time playback clock."""

    def __init__(self) -> None:
        self.inbound: asyncio.Queue[dict] = asyncio.Queue()
        self.started = time.monotonic()
        self.plays_until = 0.0  # End of all audio, including the model's padding silence.
        self.speaks_until = 0.0  # End of what a person would hear as speech.
        self.heard_since_line = False
        self.recording: list[tuple[float, bytes]] = []

    async def receive_json(self) -> dict:
        return await self.inbound.get()

    async def send_json(self, event: dict[str, Any]) -> None:
        now = time.monotonic()
        if event["event"] == "media":
            audio = base64.b64decode(event["media"]["payload"])
            begins = max(now, self.plays_until)
            self.recording.append((begins - self.started, audio))
            self.plays_until = begins + len(audio) / 8000
            if live.audible(audio):
                self.speaks_until = self.plays_until
                self.heard_since_line = True
        elif event["event"] == "mark":
            asyncio.get_running_loop().call_later(max(0, self.plays_until - now), self.inbound.put_nowait, event)

    async def play(self, audio: bytes) -> None:
        self.heard_since_line = False
        self.recording.append((time.monotonic() - self.started, audio))
        due = time.monotonic()
        for i in range(0, len(audio), FRAME):
            self.inbound.put_nowait({"event": "media", "media": {
                "track": "inbound", "payload": base64.b64encode(audio[i:i + FRAME]).decode()}})
            due += .02
            await asyncio.sleep(max(0, due - time.monotonic()))

    async def reply(self, call: asyncio.Task, timeout: float = 20) -> float | None:
        """Wait for the agent to answer and fall quiet. Returns seconds until it began speaking."""
        asked, began = time.monotonic(), None
        while time.monotonic() - asked < timeout and not call.done():
            await asyncio.sleep(.05)
            if self.heard_since_line:
                began = began or time.monotonic() - asked
                if time.monotonic() - self.speaks_until > 1.5:
                    return round(began, 2)
        return round(began, 2) if began else None

    def save(self, path: str) -> None:
        length = max((int(at_ * 8000) + len(a) for at_, a in self.recording), default=0)
        mix = [0] * length
        for begins, audio in self.recording:
            for i, byte in enumerate(audio, int(begins * 8000)):
                mix[i] += decode(byte)
        with wave.open(path, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(8000)
            out.writeframes(struct.pack(f"<{length}h", *(max(-32768, min(32767, s)) for s in mix)))


async def smoke(model: str, lines: list[bytes]) -> dict:
    row = db.create_call(brief("Reserve a table for 4 under the name Alex.", "Example Bistro",
        [f"{TABLE:%A %B %-d} at 7:00 PM.", "No deposits or fees."], ["The time is already known to be free."]),
        number="+16175550100")
    MODELS[row.id] = model
    db.update_call(row.id, status="live", authorized_identity_fields=["name"], call_sid=f"CA-{model}")
    row = db.get_call(row.id)
    assert row is not None
    phone = Phone()
    call = live.LiveCall(row, phone, "MZ-smoke")  # type: ignore[arg-type]
    running = asyncio.create_task(call.run())
    await asyncio.wait({asyncio.create_task(call.ready.wait()), running}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
    waits: list[float | None] = []
    for line in lines:
        if running.done():
            break
        await phone.play(line)
        waits.append(await phone.reply(running))
        if waits[-1] is None:
            break
    try:
        await asyncio.wait_for(running, 45)
    except TimeoutError:
        pass
    seconds = round(time.monotonic() - phone.started)
    stem = sandbox.RESULTS / f"live-{datetime.now():%Y%m%d-%H%M%S}-{model}"
    phone.save(f"{stem}.wav")
    fragments = privacy.decrypt_evidence(row.id, db.get_call(row.id).evidence)  # type: ignore[union-attr]
    turns: list[list[str]] = []
    for f in fragments:
        if not turns or turns[-1][0] != f["speaker"]:
            turns.append([f["speaker"], ""])
        turns[-1][1] += f["text"]
    problems = []
    heard = " ".join(t for who, t in turns if who == "user").lower()
    if not ("seven" in heard or "7" in heard):
        problems.append("did not transcribe the time")
    if None in waits[:-1]:  # The last line is a goodbye, which needs no answer.
        problems.append(f"went silent after line {waits.index(None) + 1}")
    if call.reason != "assistant_finished":
        problems.append(f"ended with {call.reason}")
    if call.usage.get("transport_error_type"):
        problems.append(f"{call.usage['transport_error_type']} {call.usage.get('transport_error_status', '')}")
    if fragments:
        await finalization.finalize(db.get_call(row.id))  # type: ignore[arg-type]
        event = ((db.get_call(row.id).outcome or {}).get("calendar_event") or {})  # type: ignore[union-attr]
        if event.get("start", "")[:16] != TABLE.strftime("%Y-%m-%dT%H:%M"):
            problems.append(f"report says {event.get('start') or 'no appointment'}")
    return {"model": model, "passed": not problems, "problems": problems, "answered_after_seconds": waits,
            "call_seconds": seconds, "tools": [t["name"] for t in call.usage["tools"]],
            "transcript": [f"{'BUSINESS' if w == 'user' else 'AGENT'}: {t.strip()}" for w, t in turns], "recording": f"{stem}.wav"}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live-model", nargs="+", default=[os.getenv("LIVE_MODEL", "gpt-live-1.2")])
    args = parser.parse_args()
    sandbox.install()
    original = live.session_config
    live.session_config = lambda row: {**original(row), "model": MODELS[row.id]}  # type: ignore[assignment,typeddict-item]
    async with AsyncOpenAI() as client:
        lines = list(await asyncio.gather(*(speech(client, text) for text in LINES)))
    results = await asyncio.gather(*(smoke(m, lines) for m in args.live_model), return_exceptions=True)
    for model, result in zip(args.live_model, results):
        print(json.dumps(result, indent=2) if isinstance(result, dict) else f"{model}: {type(result).__name__}: {result}")
    if not all(isinstance(r, dict) and r["passed"] for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
