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
uv run python -m evals.journeys            # owner -> assistant -> MCP tools -> call -> report; read the transcripts
uv run python -m evals.duplex -k bill      # two voice models talking; saves a recording, about $0.15 a call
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

Optional: `DATA_DIR` (SQLite location, default `./data`), `PORT` (default 2255), `RATE_LIMIT_CALLS_PER_HOUR` (default 30).

Google Calendar requires a service account JSON at the path in `GOOGLE_CALENDAR_CREDENTIALS` with the target calendar shared to the service account email.

**Secrets resolution** (`src/secrets.py`): Docker secret files at `/run/secrets/<name>` take precedence over environment variables. This means the same codebase works in Docker Compose (secrets mounted as files) and local dev (env vars from `secrets.env`).

## Architecture

This is a voice-call scheduling agent. An MCP client (e.g., Claude) uses the MCP server to orchestrate calls that book appointments, make reservations, etc.

**Call flow:**
1. MCP client calls `prepare_call(kind)` → returns the playbook for that kind of call, no model involved. The client fills it in and asks the owner for the rest
2. MCP client calls `place_call` with the whole plan → one model review returns gaps that would sink the call, once; otherwise, or on the second submission, Twilio initiates the call
3. Twilio connects the call to `/media-stream/{call_id}` → `LiveCall` bridges Twilio audio (PCMU 8kHz) to an OpenAI GPT-Live session, which delegates tools to a backend Responses model
4. After the call ends, a durable worker runs `finalize`: it extracts a `CallOutcome` from the transcript, then code writes the Google Calendar event and marks the call `completed`. Failures retry
5. MCP client calls `get_call_outcome`, which blocks with progress keepalives until the status is terminal

**Key constraint:** Only post-call finalization may write the calendar and call summaries. The live call can end abruptly, so its tools only read (availability, call history, authorized identity fields) or request a hangup.

**ASGI composition** (`src/app.py`): FastAPI (`src/server.py`) and FastMCP (`src/mcp_server.py`) are mounted as a single ASGI app. The `StreamableHTTPSessionManager` requires an explicit `run()` context before requests arrive — Starlette does not propagate lifespan to mounted sub-apps, so `app.py` starts the session manager as an asyncio background task in FastAPI's startup handler. The MCP endpoint is at `/mcp/` (trailing slash required; `/mcp` returns a 307).

**Prompts:** three layers. `src/playbooks/*.yaml` says what to find out before each kind of call and how to handle it. `src/voice.py` is how the agent sounds. `TASK_POLICY` in `src/policy.py` is shared by the backend, completion check and finalization, so an edit there changes all three. Run `evals.text_sim` and `evals.journeys` before and after any prompt change, and add a rule only when a scenario fails repeatedly.

**Eval spend:** `evals/budget.py` meters every eval in `data/evals/spend.jsonl` and stops at `EVAL_BUDGET_USD` (default 12). `live_smoke` voice time is not metered.

**Identity fields:** values from `user_info.yaml.enc` are never put in prompts or returned to MCP clients, who see only field names. The backend reads one with `get_identity_field`, and only if the owner authorized that field for that call (`src/privacy.py`).

**Persistence** (`src/persistence.py`): SQLModel + SQLite. `CallRecord` holds the brief, lifecycle status, encrypted transcript and outcome. `history()` serves past summaries to later calls.

**Telemetry** (`src/telemetry.py`): logs are JSON lines on stdout. `event()` marks call milestones and `failure()` records an error's type and line, never its message. Each finished call logs `call_finished` and keeps the same report in `CallRecord.usage["report"]`, which the `call_metrics` MCP tool reads. No numbers, transcripts or tool arguments. Every broad `except` on the call path must call `failure()`.

**Asking the owner mid-call** (`src/owner.py`): the backend's `ask_owner` opens an in-memory question. A client waiting in `get_call_outcome` puts it to the owner, by elicitation or by returning `owner_question` for `answer_question`. `LiveCall.relay_answer` feeds the reply to the voice. If no client is waiting, the tool says so and the agent leaves the point open.

**Transcripts:** `DEBUG_TRANSCRIPTS=true` adds a `call_transcript` MCP tool for debugging. It is off by default and must stay off in anything launched to other people.

**Live audio** (`src/live.py`): GPT-Live streams audio continuously and pads with silence, so use `audible()` rather than the arrival of audio to decide whether the agent is speaking.

## Project Structure Hints

- `src/mcp_server.py` — the MCP tools; `src/call_service.py` — placement and Twilio lifecycle
- `src/playbooks.py`, `src/review.py` — what a call needs, and the check before dialling; `src/domain.py` — contracts shared by everything
- `src/live.py` — the call itself; `src/call_tools.py` — tools available during it; `src/completion.py` — decides when it is over
- `src/finalization.py` — outcome extraction, calendar write, recovery worker
- `evals/` — `scenarios.py` (businesses with hidden facts, scored in code), `text_sim.py`, `live_smoke.py`, `sandbox.py` (synthetic owner). Results go to `data/evals/`

## Adding a Kind of Call

Add `src/playbooks/<kind>.yaml` with the same keys as its neighbours. The file stem is the `kind` clients pass, and `description` is how they choose it. Keep `settle_first` to things a call fails without. Add a journey to `evals/journeys.py`.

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
