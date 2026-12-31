"""Questions the phone agent puts to the owner while a call is live.

The owner is reached through whichever MCP client is waiting on get_call_outcome. Held in memory: a question dies with its call.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

ANSWER_SECONDS = 75  # About as long as someone will stay on the line for "let me check".
WATCH_SECONDS = 20


@dataclass
class OwnerQuestion:
    text: str
    asked: float = field(default_factory=time.monotonic)
    answer: asyncio.Future[str | None] = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def seconds_left(self) -> float:
        return max(0.0, ANSWER_SECONDS - (time.monotonic() - self.asked))


_open: dict[str, OwnerQuestion] = {}
_watched: dict[str, float] = {}


def watching(call_id: str) -> None:
    """A client is waiting on this call, so a question would reach the owner."""
    _watched[call_id] = time.monotonic()


def ask(call_id: str, text: str) -> OwnerQuestion | None:
    """Open a question, or None if nobody is there to answer or one is already open."""
    if call_id in _open or time.monotonic() - _watched.get(call_id, float("-inf")) > WATCH_SECONDS:
        return None
    _open[call_id] = OwnerQuestion(text)
    return _open[call_id]


def pending(call_id: str) -> OwnerQuestion | None:
    question = _open.get(call_id)
    return question if question and not question.answer.done() else None


def answer(call_id: str, text: str | None) -> bool:
    """False when it came too late. None means the owner chose not to answer."""
    question = pending(call_id)
    if question is None:
        return False
    question.answer.set_result(text)
    return True


def settle(call_id: str) -> None:
    question = _open.pop(call_id, None)
    if question and not question.answer.done():
        question.answer.set_result(None)


def forget(call_id: str) -> None:
    settle(call_id)
    _watched.pop(call_id, None)
