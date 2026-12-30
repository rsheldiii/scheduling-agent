"""Three owner-facing tools: talk the call through, place it, wait for the outcome."""
from __future__ import annotations

import asyncio

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ClientCapabilities, ElicitationCapability
from pydantic import Field, create_model

from . import call_service as service
from .domain import CallBrief, RecipientContext


def _build_transport_security() -> TransportSecuritySettings:
    domain = service.config()["domain"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["localhost:*", "127.0.0.1:*", *([domain, f"{domain}:*"] if domain else [])],
        allowed_origins=["http://localhost:*", "http://127.0.0.1:*", *([f"https://{domain}"] if domain else [])])


mcp = FastMCP("scheduling-agent", streamable_http_path="/", transport_security=_build_transport_security(),
    instructions="""Phone calls on the owner's behalf. Describe the task to discuss_call and follow the
next_step it returns; keep talking to the same request_id until ready is true, then place_call, then
get_call_outcome. Never invent answers or infer the owner's consent.""")


async def _ask_owner(ctx: Context | None, message: str, fields: dict[str, tuple[type, str]]) -> tuple[str, dict]:
    """Put a flat form to the human through the client, bypassing the client model.

    Returns ("unsupported", {}) when the client cannot elicit, so callers fall
    back to the open-items path. Form mode never carries secret values.
    """
    if ctx is None or not fields:
        return "unsupported", {}
    try:
        if not ctx.session.check_client_capability(ClientCapabilities(elicitation=ElicitationCapability())):
            return "unsupported", {}
        form = create_model("OwnerInput", **{  # type: ignore[call-overload]
            name: (kind | None, Field(default=None, description=text[:500])) for name, (kind, text) in fields.items()})
        result = await ctx.elicit(message[:2000], form)
    except Exception:
        return "unsupported", {}
    data = result.data.model_dump(exclude_none=True) if result.action == "accept" else {}
    return result.action, data


@mcp.tool()
async def discuss_call(message: str, request_id: str | None = None, to: str | None = None,
                       recipient_context: RecipientContext | None = None,
                       answers: dict[str, str] | None = None, ctx: Context = None) -> dict:  # type: ignore[assignment]
    """Plan a phone call with the owner's calling agent, one turn at a time.

    First turn: say what the owner wants in message, with the E.164 number in `to` when known (prior
    calls with that number inform the plan) and public recipient_context you have resolved. Later
    turns: pass the same request_id with answers keyed by open item ID and anything else you learned
    in message. The agent re-plans every turn, so an answer may open or close other items. The result
    has reply, open_items (each with resolver: client = you may look it up, owner = ask the human; and
    why), ready, and next_step. Never put secret identity values in message or answers.
    """
    state = await service.discuss_call(message, request_id, to, recipient_context, answers)
    owner: dict[str, tuple[type, str]] = {i["id"]: (str, i["text"]) for i in state.get("open_items", []) if i["resolver"] == "owner"}
    if owner and state.get("turns_remaining"):
        action, data = await _ask_owner(ctx, state["reply"] or "The calling agent needs your input.", owner)
        given = {k: v for k, v in data.items() if v.strip()}
        if action == "accept" and given:
            state = await service.discuss_call("", state["request_id"], answers=given)
            state["owner_answered_directly"] = sorted(given)
    return state


@mcp.tool()
async def place_call(request_id: str, to: str, authorized_identity_fields: list[str] | None = None,
                     voice: str | None = None, ctx: Context = None) -> dict:  # type: ignore[assignment]
    """Place a call whose plan is ready. Dials immediately, exactly once; retries never redial.

    authorized_identity_fields: only profile field NAMES the owner agreed to share on this specific
    call. Where the client supports it the owner is asked directly and that answer is used instead.
    If required items are still open nothing is dialed and they are returned.
    """
    row = service.require_call(request_id)
    brief = CallBrief.model_validate(row.brief)
    wanted = sorted({*brief.identity_fields, *(authorized_identity_fields or [])} - {"name"})
    if row.status == "awaiting_info" and not brief.missing_questions() and wanted:
        action, data = await _ask_owner(
            ctx, f"Calling {brief.recipient or to}: {brief.goal}\nWhich details may the assistant share if asked?",
            {f: (bool, f"Share {f.replace('_', ' ')} on this call") for f in wanted})
        if action in ("decline", "cancel"):
            return {**service.snapshot(row), "ready": True, "error": "Not placed: the owner dismissed the sharing prompt."}
        if action == "accept":
            authorized_identity_fields = [f for f in wanted if data.get(f)]
    return await service.place_call(request_id, to, authorized_identity_fields, voice)


@mcp.tool()
async def get_call_outcome(request_id: str, poll: bool = False, ctx: Context = None) -> dict:  # type: ignore[assignment]
    """Wait for outcome and calendar status with progress keepalives; poll=True returns immediately."""
    elapsed = 0
    while True:
        row = service.require_call(request_id)
        if poll or row.status in service.TERMINAL:
            return service.snapshot(row)
        await asyncio.sleep(5)
        elapsed += 5
        if ctx is not None:
            await ctx.report_progress(elapsed)
