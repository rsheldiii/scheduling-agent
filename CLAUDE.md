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
3. Twilio connects the call to a WebSocket → `TwilioHandler` bridges Twilio audio (PCMU 8kHz) to OpenAI Realtime API
4. After call ends, `post_call` agent runs (non-realtime): summarizes transcript, creates Google Calendar event, appends to memory log, marks request `completed`
5. MCP client calls `get_call_outcome` which blocks with SSE keepalive until status is `completed`

**Key constraint:** Only the post-call agent may write to persistent state (calendar, memory). The realtime agent is ephemeral — it reads memory/calendar on startup but must not write, since the call can end abruptly before a tool call completes.

**ASGI composition** (`src/app.py`): FastAPI (`src/server.py`) and FastMCP (`src/mcp_server.py`) are mounted as a single ASGI app. The `StreamableHTTPSessionManager` requires an explicit `run()` context before requests arrive — Starlette does not propagate lifespan to mounted sub-apps, so `app.py` starts the session manager as an asyncio background task in FastAPI's startup handler. The MCP endpoint is at `/mcp/` (trailing slash required; `/mcp` returns a 307).

**Agent prompts** are YAML templates under `src/agent_factory/*/prompts/`. Outgoing call prompts are keyed by scenario (e.g., `doctor_appointment`, `restaurant_reservation`). User PII from `user_info.yaml.enc` is decrypted at runtime and injected into prompts as template variables (`{name}`, `{age}`, `{date_of_birth}`, `{ssn_last_four}`, `{additional_context}`).

**Persistence** (`src/persistence.py`): SQLModel + SQLite. Single `Request` table tracks MCP call lifecycle. `src/tools/memory.py` is a separate append-only SQLite log of call outcomes, loaded into realtime agent context on each call.

**Audio bridge** (`src/twilio_handler.py`): Handles the WebSocket from Twilio, converts audio, manages playback tracking (mark → bytes), runs three concurrent asyncio tasks (realtime events, Twilio messages, end-call watcher), and captures a full transcript on hangup.

## Project Structure Hints

- `src/agent_factory/realtime/agent.py` — factory for incoming vs. outgoing realtime agents; `_PHONE_PERSONA` block (lines 19–44) contains shared behavioral rules injected into every call
- `src/agent_factory/post_call/agent.py` — non-realtime agent; tools are `create_calendar_event`, `add_memory`, `get_current_time` (no read-only tools; it only writes)
- `src/mcp_server.py` — the three MCP tools exposed to external clients
- `src/twilio_handler.py` — core real-time orchestration; most complexity lives here
- `src/tools/user_info.py` — PII encryption (PBKDF2-SHA256, 600k iterations) and template variable substitution

## Adding a New Outgoing Call Scenario

Create `src/agent_factory/realtime/prompts/outgoing/<scenario_key>.yaml`:

```yaml
name: "Human-Readable Name"
description: "One-line description shown to the discuss_call planner for scenario selection"
required_context:
  - "What additional info the agent needs before calling"
voice: cedar  # optional; omit to use default
instructions: |
  You are {name}, calling to ...

  {additional_context}

  Once confirmed and goodbyes exchanged, call end_call.
```

The file stem becomes the scenario key (e.g., `restaurant_reservation.yaml` → key `restaurant_reservation`). The `discuss_call` planner sees `description` and `required_context` when choosing a scenario. Template variables `{name}`, `{age}`, `{date_of_birth}`, `{ssn_last_four}` are always available; `{additional_context}` carries user-supplied answers from the MCP workflow.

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
