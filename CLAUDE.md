# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
uv sync

# Run server (port 2255)
uv run python main.py serve

# Run all tests
uv run pytest

# Run a single test file
uv run pytest tests/test_endpoints.py

# Simulated calls against an LLM business (spends OpenAI tokens, never dials)
uv run python -m evals.text_sim            # -k filter, -n runs, -v transcripts, --model
uv run python -m evals.live_smoke          # real voice model over a fake Twilio socket

# Type check
uv run mypy src/

# Encrypt user_info.yaml → user_info.yaml.enc
uv run python main.py encrypt

# Docker
docker compose up --build
```

## Configuration

Copy `.env.example` to `secrets.env`. Required variables:
- `OPENAI_API_KEY`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `PHONE_NUMBER_FROM`
- `DOMAIN` — public hostname without `https://` (use ngrok for local dev)
- `USER_INFO_SECRET` — password for `user_info.yaml.enc` decryption
- `TWILIO_SIGNATURE_VALIDATION=false` — disable for local dev/testing

Optional: `DATA_DIR` (SQLite location, default `./data`), `PORT` (default 2255), `RATE_LIMIT_CALLS_PER_HOUR` (default 30), `PLANNING_MAX_TURNS` (default 8).

Google Calendar requires a service account JSON at the path in `GOOGLE_CALENDAR_CREDENTIALS` with the target calendar shared to the service account email.

**Secrets resolution** (`src/secrets.py`): Docker secret files at `/run/secrets/<name>` take precedence over environment variables. This means the same codebase works in Docker Compose (secrets mounted as files) and local dev (env vars from `secrets.env`).

## Architecture

This is a voice-call scheduling agent. An MCP client (e.g., Claude) uses the MCP server to orchestrate calls that book appointments, make reservations, etc.

**Call flow:**
1. MCP client calls `discuss_call` → the planner re-plans from the whole dialogue each turn and returns a reply, open items (`resolver`: `client` may look it up, `owner` must be asked) and `ready`. Repeat with the same `request_id` and answers until ready (capped by `PLANNING_MAX_TURNS`)
2. MCP client calls `place_call` with the owner-authorized identity field names → server code checks no required item is open, Twilio initiates the outbound call
3. Twilio connects the call to `/media-stream/{call_id}` → `LiveCall` bridges Twilio audio (PCMU 8kHz) to an OpenAI GPT-Live session, which delegates tools to a backend Responses model
4. After the call ends, a durable worker runs `finalize`: it extracts a `CallOutcome` from the transcript, then code writes the Google Calendar event and marks the call `completed`. Failures retry
5. MCP client calls `get_call_outcome`, which blocks with progress keepalives until the status is terminal

**Key constraint:** Only post-call finalization may write the calendar and call summaries. The live call can end abruptly, so its tools only read (availability, call history, authorized identity fields) or request a hangup.

**ASGI composition** (`src/app.py`): FastAPI (`src/server.py`) and FastMCP (`src/mcp_server.py`) are mounted as a single ASGI app. The `StreamableHTTPSessionManager` requires an explicit `run()` context before requests arrive — Starlette does not propagate lifespan to mounted sub-apps, so `app.py` starts the session manager as an asyncio background task in FastAPI's startup handler. The MCP endpoint is at `/mcp/` (trailing slash required; `/mcp` returns a 307).

**Prompts:** `TASK_POLICY` in `src/policy.py` is shared by planning, the voice model, its backend, the completion check and finalization, so an edit there changes all five. Role-specific instructions sit beside their code. Run `evals.text_sim` before and after any prompt change, and add a rule only when a scenario fails repeatedly.

**Identity fields:** values from `user_info.yaml.enc` are never put in prompts or returned to MCP clients, who see only field names. The backend reads one with `get_identity_field`, and only if the owner authorized that field for that call (`src/privacy.py`).

**Persistence** (`src/persistence.py`): SQLModel + SQLite. `CallRecord` holds the brief, lifecycle status, encrypted transcript and outcome. `history()` serves past summaries to later calls.

**Live audio** (`src/live.py`): GPT-Live streams audio continuously and pads with silence, so use `audible()` rather than the arrival of audio to decide whether the agent is speaking.

## Project Structure Hints

- `src/mcp_server.py` — the three MCP tools; `src/call_service.py` — planning turns, placement and Twilio lifecycle
- `src/preparation.py` — the planner; `src/domain.py` — contracts shared by everything
- `src/live.py` — the call itself; `src/call_tools.py` — tools available during it; `src/completion.py` — decides when it is over
- `src/finalization.py` — outcome extraction, calendar write, recovery worker
- `evals/` — `scenarios.py` (businesses with hidden facts, scored in code), `text_sim.py`, `live_smoke.py`, `sandbox.py` (synthetic owner). Results go to `data/evals/`

## Adding a New Outgoing Call Scenario

Create `src/scenarios/<scenario_key>.yaml`:

```yaml
name: Human-readable name
description: One line the planner uses to choose this scenario.
required_context:
  - What the planner may need to know before calling
instructions: Guidance for the planner. It reaches the phone agent only through the brief.
```

The file stem is the scenario key. Add a matching business to `evals/scenarios.py`.

## Local MCP Override

`.mcp.json` is gitignored. Create it at the project root to register the local server for project-scoped MCP access:

```json
{
  "mcpServers": {
    "scheduling-agent": {
      "type": "http",
      "url": "http://localhost:2255/mcp/",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```
