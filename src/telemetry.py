"""What happened on each call, in numbers: JSON log lines for searching, and a report kept with the call.

Nothing here may carry phone numbers, transcripts, tool arguments or exception messages, any of which can be private.
"""
from __future__ import annotations

import json
import logging
import sys
import traceback
from datetime import datetime
from statistics import median
from typing import Any

logger = logging.getLogger("calls")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {"level": record.levelname.lower(), "logger": record.name, "message": record.getMessage(),
                **getattr(record, "fields", {})}
        if record.exc_info:
            line["traceback"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def configure() -> None:
    """One JSON object per line on stdout. Hosts such as Railway file everything on stderr as an error."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def event(name: str, call_id: str | None = None, **fields: Any) -> None:
    logger.info(name, extra={"fields": {"event": name, "call_id": call_id, **fields}})


def failure(where: str, exc: BaseException, call_id: str | None = None) -> None:
    """Record the kind of error and the line it came from, but never its text."""
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if "/src/" in f.filename]
    status = next((v for v in (getattr(exc, "status_code", None), getattr(exc, "status", None)) if isinstance(v, int)), None)
    logger.error("failure", extra={"fields": {
        "event": "failure", "where": where, "call_id": call_id, "error": type(exc).__name__, "status": status,
        "at": f"{frames[-1].filename.rsplit('/', 1)[-1]}:{frames[-1].lineno}" if frames else None}})


def _seconds(start: str | None, end: str | None) -> float | None:
    return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds(), 1) if start and end else None


def report(row: Any) -> dict[str, Any]:
    """Everything worth comparing between calls. A reply under 200 ms means we started before they had finished."""
    usage = row.usage or {}
    replies = usage.get("replies_ms", [])
    tools = usage.get("tools", [])
    return {
        "direction": row.direction, "kind": row.scenario, "voice": row.voice,
        "end_reason": row.end_reason, "seconds": _seconds(row.dialed_at or row.created_at, row.ended_at),
        "ready_ms": usage.get("ready_ms"), "first_speech_ms": usage.get("first_speech_ms"),
        "replies": len(replies),
        "reply_ms_median": round(median(replies)) if replies else None, "reply_ms_worst": round(max(replies)) if replies else None,
        "talked_over": sum(r < 200 for r in replies),
        "tools": [{k: t.get(k) for k in ("name", "status", "elapsed_ms")} for t in tools],
        "owner_questions": usage.get("owner_questions", []),
        "completion_check_failures": usage.get("completion_check_failures", 0),
        "backend_tokens": sum(u.get("total_tokens", 0) for u in usage.get("backend", {}).values()),
        "voice_usage": usage.get("voice"),
    }
