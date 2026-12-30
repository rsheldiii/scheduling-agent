"""What the evals have cost, with a hard stop. Prices are USD per million tokens (input, cached, output)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openai.resources.responses import AsyncResponses

LEDGER = Path(__file__).resolve().parents[1] / "data" / "evals" / "spend.jsonl"
PRICES = {"gpt-6.1-terra": (1, .05, 5), "gpt-6-luna": (.1, .01, .5), "gpt-6.2-sol": (2, .1, 10), "gpt-6.3-astra": (8, .4, 40),
          "gpt-5.6-terra": (2, .2, 12)}
LIVE_PER_MINUTE = .05
AUDIO_JUDGE = (32, 2.5, 10)  # gpt-audio-1.5: audio in, text in, text out


class OverBudget(BaseException):
    """Not an Exception, so no handler can swallow it and keep spending."""


def spent() -> float:
    if not LEDGER.exists():
        return 0
    return sum(json.loads(line)["usd"] for line in LEDGER.read_text().splitlines())


def check() -> None:
    limit = float(os.getenv("EVAL_BUDGET_USD", "12"))
    if spent() >= limit:
        raise OverBudget(f"Eval spend ${spent():.2f} has reached the ${limit:.2f} limit")


def record(what: str, usd: float) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as out:
        out.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "what": what, "usd": round(usd, 6)}) + "\n")


def tokens(model: str, usage: Any) -> None:
    usage = usage if isinstance(usage, dict) else usage.model_dump()
    fresh, cached, out = PRICES.get(model, (8, 8, 40))  # Unknown models are assumed expensive.
    hit = (usage.get("input_tokens_details") or {}).get("cached_tokens") or 0
    record(model, ((usage["input_tokens"] - hit) * fresh + hit * cached + usage["output_tokens"] * out) / 1e6)


def install() -> None:
    """Meter every Responses request made in this process, including the application's own."""
    for name in ("create", "parse"):
        original = getattr(AsyncResponses, name)

        async def metered(self: Any, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            check()
            response = await _original(self, *args, **kwargs)
            if getattr(response, "usage", None):
                tokens(kwargs["model"], response.usage)
            return response
        setattr(AsyncResponses, name, metered)
