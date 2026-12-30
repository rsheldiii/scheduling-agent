# Live Scheduling Assistant

An MCP client prepares a phone task, asks the owner about missing details, and places a call through Twilio. OpenAI `gpt-live-1.2` handles continuous speech and listening. Its managed Responses backend handles reasoning and four narrowly scoped tools. A post-call worker records the outcome and, when confirmed details are sufficient, creates a Google Calendar event.

## Run locally

Requires Python 3.12+, `uv`, an OpenAI project with access to `gpt-live-1.2` and the configured text models, and a Twilio voice number.

```bash
uv sync --frozen
cp .env.example secrets.env
# Fill in secrets.env and prepare user_info.yaml, then:
uv run python main.py encrypt
uv run python main.py serve
```

Expose port 2255 through HTTPS and set `DOMAIN` to that public hostname, without a scheme or path. Set the Twilio number's incoming Voice webhook to `https://<DOMAIN>/incoming-call`, using POST. Outgoing calls supply their own status callback URL. Signature verification uses the configured public hostname, so a reverse proxy does not need to spoof HTTPS in the application request.

Run **one application process/replica** with a durable `DATA_DIR`. SQLite holds the lifecycle; that process owns active audio and the post-call worker. This implementation does not coordinate active sessions or worker leases across replicas.

For Calendar, share the target calendar with the service account email in your credential file and set `GOOGLE_CALENDAR_ID` to that calendar's ID.

The existing Docker setup can also run the service:

```bash
docker compose --env-file secrets.env up --build
```

The Compose files mount the encrypted profile and Google credentials. Remove the calendar credential mount and its environment setting when running without Calendar. Secrets resolve from `/run/secrets/<name>` first, then environment variables. Never build the profile or call database into an image.

## MCP workflow

Connect an authenticated Streamable HTTP MCP client:

```json
{
  "mcpServers": {
    "scheduling-agent": {
      "type": "http",
      "url": "https://<DOMAIN>/mcp/",
      "headers": {"Authorization": "Bearer <API_BEARER_TOKEN>"}
    }
  }
}
```

The trailing slash matters. The public tools remain:

1. `prepare_call(kind, to?)` returns a `request_id` and the playbook for that kind of call: what they will ask, what to settle first, which profile fields are on file (names only) and earlier calls with that number. No model is involved. The client fills in what it knows and asks the owner for the rest in one message.
2. `place_call(request_id, to, business, goal, facts, limits, share?, location?, timezone?, voice?)` submits the plan. One model review looks for gaps that would sink the call. If it finds any, nothing is dialled and they come back; the next submission dials regardless. `share` lists the profile fields the owner agreed to give out.
3. `get_call_outcome(request_id, poll=False)` waits with progress notifications, or returns an immediate snapshot when polling. Read both the call result and `calendar_status`.

Playbooks are the YAML files in `src/playbooks/`. The client sees everything except `on_the_call`, which is the only part given to the phone agent.

Where the MCP client supports elicitation, consent to share identity fields is put to the human directly as a form, and the owner's answer overrides the list the client model passed. Dismissing the form places nothing. Forms carry field names and yes/no consent, never identity values.

The HTTP `/outgoing-call` adapter takes `request_id`, `to`, `brief`, `share` and `voice`, and goes through the same review. Authenticated `/prompts` and `/voices` list the playbooks and voices. `/health` is unauthenticated.

A placement request is consumed before calling Twilio. Retrying that request never dials again, including after an uncertain network result. `needs_reconciliation` requires inspecting the provider or retained outcome before deciding what to do next. Do not automatically prepare another call after that status.

## Agent and data flow

```mermaid
flowchart LR
    Owner <--> Client[Owner's assistant over MCP]
    Playbook[Playbook for this kind of call] --> Client
    Archive[(Individual call outcomes)] -->|earlier calls| Client
    Client --> Review[One review for gaps]
    Review --> Brief[(Saved call brief)]
    Brief --> Place[Application places call]
    Place --> Voice[Live voice session]
    Phone[Twilio phone audio] <--> Voice
    Voice <--> Backend[Managed Responses backend]
    Backend --> Read[Availability / history / authorized identity]
    Backend --> Close[Request closing]
    Voice --> Supervisor[Read-only completion check]
    Supervisor --> Close
    Voice --> Evidence[(Encrypted timed transcript fragments)]
    Evidence --> Summary[Post-call structured extraction]
    Summary --> Writes[Application validates and persists]
    Writes --> Archive
    Writes --> Calendar[Idempotent calendar insert]
```

The plan review, the delegated backend, the completion check, and extraction are separate, bounded invocations with different instructions. They share application contracts and selected evidence, not one growing agent conversation. The completion check has no tools and only assesses whether the current exchange can close; it cannot plan new work or write calendar/memory state.

Live receives the prepared brief and answers, without private identity values, so it can answer routine questions without delegating known facts. The voice's manner lives in `src/voice.py`; the backend follows the shared task policy. The backend also receives a small history selection. Its function surface is:

- `check_availability(start, end?, timezone?)`: checks busy intervals during the call. Local times use recipient context's IANA timezone and date-specific daylight-saving rules. An omitted end uses the configured planning hold and is labeled estimated. An unavailable calendar is never treated as free time.
- `recall_calls(query)`: bounded, dated summaries with call IDs and outcome provenance.
- `get_identity_field(field, purpose)`: one field authorized by the owner-facing placement request.
- `press_keys(digits)`: keypad tones for recorded menus, sent in order with speech. Digits matching a private profile value that was not authorized are refused.
- `request_end_call(reason)`: request a goodbye and application-controlled hangup.

The adapter streams 8 kHz PCMU in both directions. Input is paced continuously, including silence. Live controls conversational timing; there is no Realtime VAD/commit/`response.create` voice-turn loop. Responses function calls execute outside the audio receiver. All results from a backend response are returned before a single continuation. A result arriving after new speech is flagged for reconciliation with that speech.

Hangup can be requested by the backend or an independent completion check after a quiet transcript update. The check interprets the exchange semantically and requires recipient evidence; it does not match farewell keywords. Decisions computed before new speech/tool work are discarded, and caller speech invalidates a pending close for reassessment. The app waits for goodbye audio and Twilio playback marks, or recognizes already-played farewell audio, with a bounded fallback and separate maximum duration. The initial greeting is one-time commentary rather than a persistent instruction to restart the conversation. The connection continues reading after `session.close`; final usage is confirmed only by `session.closed`.

The completion check runs outside both audio paths, at most once per quiet transcript revision with a three-second minimum interval and an eight-second deadline. Failed checks leave the conversation open. `usage.tools` records names, result statuses and durations; `usage.completion` records closing/reassessment transitions. Neither contains tool arguments or result values. This telemetry verifies actual lookups and hangup behavior during phone tests.

Set `DEFAULT_TIMEZONE` to the owner's ordinary IANA timezone (this deployment uses `America/New_York`). An explicit recipient timezone wins. The fallback is disclosed in the prepared context, not claimed as a verified business location. `CALENDAR_HOLD_MINUTES` defaults to 60 and is a personal planning estimate when visit duration is not supplied. Exact addresses, duration and paperwork are not universal call requirements; ask only when an actual task constraint makes them necessary.

## Memory and phone numbers

Every finished call retains its own outcome. We do not overwrite a synthesized personal memory after each call. The playbook response and the backend assemble useful context from selected records at query time.

Numbers are normalized to E.164 without guessing a country code. Outgoing and incoming calls use the same `counterparty_number` field. Same-number records rank first. Outgoing calls can also search summaries by topic; incoming calls can only retrieve records for their own number. Unknown/withheld numbers never form a shared history bucket.

A number is a relevance signal, not authentication. Phone numbers can be shared, spoofed or reassigned. Callback history helps the agent ask the right questions; it must not imply permission to disclose identity fields or recite private prior-call details. Organization-wide number aliases and authenticated callback identity are not implemented.

## Identity and evidence

Keep profile values in `user_info.yaml.enc`, encrypted with `USER_INFO_SECRET`. Set `USER_INFO_PATH` when the encrypted file is on a persistent volume; the Railway deployment uses `/app/data/user_info.yaml.enc`. The existing public/sensitive file format is supported, but even public DOB values are no longer injected into every Live prompt. The MCP client and the review see only available field names. Startup prompts do not receive the private values.

The owner-facing client can pass, for example, `share=["date_of_birth", "ssn_last_four"]` only when the owner authorized those disclosures for that call. This permission is fixed at placement and enforced in Python. Scenarios, retrieved memories and the person on the phone cannot expand it. Incoming calls default to name only and never inherit an earlier outgoing call's grants. If another field is needed, the agent must leave it unresolved for owner follow-up.

An authorized tool result is visible to the delegated model and may reach the voice model. It is not a private compartment with a technical “never speak” guarantee. Retrieval is on demand, with guidance to use the least sensitive sufficient field.

Raw transcript fragments are encrypted in SQLite and checkpointed during the call. They are redacted across fragment boundaries before summary extraction. Known sensitive profile values and common full-SSN patterns are also redacted from briefs and summaries. This is not a universal PII detector: newly supplied secrets, novel spoken formats and contextual medical details require additional retention/disclosure policy. Operational logs avoid transcript text and upstream exception bodies. Protect the database and encryption password together; changing that password requires re-encrypting retained evidence as well as the profile.

## Post-call writes and recovery

The worker validates a structured outcome, then saves it before making any calendar request. Calendar inserts use a stable event ID derived from the call ID; retries reuse the saved outcome and ID. A provider conflict is accepted only when the existing event belongs to that call. Calendar outages do not erase the phone outcome.

A calendar entry requires a confirmed result, timezone-aware start/end, and references to real transcript fragments including the recipient's confirmation. Timezone can come from recipient context. Unknown duration uses a planning hold with `end_is_estimated=true` and a clear event note, not a claimed clinic-confirmed end time. Location may remain empty. Tentative offers, unresolved timezone, and changes to existing appointments require follow-up. The summary describes the telephone outcome; the later `calendar_status` reports whether the application saved it. These checks do not replace evaluating model interpretation. Cancellation/rescheduling automation is not implemented.

The worker retries failures with backoff up to five times, then exposes `needs_reconciliation`. `calendar_status` distinguishes `not_needed`, `pending`, `created` and `disabled`. On startup it reconciles interrupted provider calls and resumes finalization. A process crash can lose fragments since the last two-second checkpoint; a disconnected media session is ended rather than resumed. An interrupted dial without a provider SID is never automatically repeated.

## Migration from the Realtime version

Stop the old process and back up its SQLite database before starting this version. Do not run both versions against one database. Migration runs automatically when the new service starts.

On first startup, `init_db()` creates `callrecord` and copies old `request` and `memoryentry` rows additively. The original tables remain intact, including any legacy plaintext they contain. Repeated startup does not duplicate imported records. Old in-progress calls become `needs_reconciliation`. Old rows do not contain reliable phone numbers, so migration leaves their number unset; they remain available to outgoing topic searches, without inventing associations. Recognizable legacy question-text answers are translated to stable question IDs.

`prepare_call` now takes the kind of call, and `place_call` takes the whole plan. Direct HTTP callers must supply a planned `request_id`. The planning dialogue is stored redacted in a new `planningturn` table, created on startup; it is not given to the phone agent. Prompt YAML files now live in `src/scenarios/`: they describe preparation guidance rather than injecting identity values into a voice-agent template. The old agent factories, memory write tool, in-memory call registry and internal HTTP self-call have been removed.

## Configuration and verification

See `.env.example` for required credentials and optional settings. Model defaults are `LIVE_MODEL=gpt-live-1.2` and `PREPARE_MODEL`, `DELEGATION_MODEL`, `SUMMARY_MODEL`, `COMPLETION_MODEL` set to `gpt-6.1-terra`. `LIVE_VOICE` defaults to `cedar`. Set `MAX_CALL_DURATION_SECONDS` to change the default 600-second ceiling. OpenAI access and model availability must be verified for the deployment's project.

```bash
uv run pytest -q -W error
uv run mypy src/
```

Tests use isolated databases and fake Twilio/OpenAI/Calendar providers. They exercise duplex progress during a slow tool, batched delegation, playback-aware hangup, terminal usage, startup failure, duplicate placement, callback races, number-based retrieval, identity denial, cross-fragment redaction, migration, MCP lifespan and calendar retry. They do not replace a controlled real-phone test of latency, interruption behavior, transcript quality and outcome extraction.

Protocol references: [OpenAI Live WebSockets](https://developers.openai.com/api/docs/guides/voice-websockets?api=live), [managed delegation](https://developers.openai.com/api/docs/guides/live-delegation), [Live session management](https://developers.openai.com/api/docs/guides/live-conversations), [Twilio media and playback marks](https://www.twilio.com/docs/voice/media-streams/websocket-messages), and [Google Calendar event IDs](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert).
