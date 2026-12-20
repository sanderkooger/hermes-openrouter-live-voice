# Configuration reference

Two places hold configuration:

- **Persona files** (`personas/*.yaml`) — who the bot is. No secrets.
- **Environment variables** (`.env`) — keys and service settings.

Changes to either need a restart: `docker compose up -d` (for `.env`) or `docker compose restart` (personas).

## Persona files

One YAML file per persona in `PERSONAS_DIR`. Every `*.yaml` / `*.yml` file is loaded; the file name does not
matter (the `name` field does). Files matching `*.local.yaml` are gitignored — handy for personal personas in a
fork. Unknown keys are rejected so typos surface immediately.

A broken persona never stops the service: it appears greyed out in the UI as *(unavailable)* with the reason,
and the same reason is logged at startup.

```yaml
name: assistant
display_name: "Assistant"
voice_model: fish-audio/realtime-1-mini
voice: reese
instructions: |
  You are the voice of Assistant...
  When the user asks for anything that needs real work (actions, tools, looking things up, tasks), call ask_hermes.
  Keep voice replies short, natural, spoken.
hermes_profile: assistant
# optional:
# delegate_tool_name: ask_hermes
# delegate_timeout_s: 300
# transcription_model: whisper-1
```

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `name` | string | yes | – | Persona id. Must match `[a-z][a-z0-9_-]*`, max 48 chars. Used in the URL (`/?persona=<name>`) and to derive env variable names. Must be unique. |
| `display_name` | string | no | `name`, title-cased | Label shown in the persona picker. |
| `voice_model` | string | yes | – | OpenRouter realtime model slug (`vendor/model`). See the cost table in the README. |
| `voice` | string | no | omitted → model default | Voice name, sent as `audio.output.voice`. Names are model specific. |
| `instructions` | string | yes | – | System prompt of the **voice model**. See below. |
| `hermes_profile` | string | yes | – | Hermes profile the delegate tool talks to. `default` = the default agent. Characters `[A-Za-z0-9._-]`. |
| `delegate_tool_name` | string | no | `ask_hermes` | Name of the function declared to the voice model. If you change it, change it in `instructions` too. |
| `delegate_timeout_s` | number | no | `300` | Read timeout for one delegate call (1–3600). Agent loops can be slow. |
| `transcription_model` | string | no | unset | If set, sent as `audio.input.transcription.model` to request transcripts of the user's speech. Support and accepted values depend on the voice model; leave unset if unsure. |

### Writing `instructions`

The voice model is not your agent — it is the agent's voice. Good instructions:

1. State that it is the voice of the persona in a live spoken conversation.
2. Tell it to call `ask_hermes` for **anything that needs real work**: actions, tools, lookups, questions about
   the user's systems/files/memory, tasks. Pass the user's full request.
3. Tell it to say a short filler first ("one moment…"), because the agent can take a while.
4. Tell it to *speak* the result: summarise markdown, code, URLs and long lists rather than reading them out.
5. Forbid inventing facts or claiming actions that did not happen.
6. Keep replies short and natural; reply in the user's language.

[`personas/example.yaml`](../personas/example.yaml) is a working template.

### What the voice model is told about the tool

```json
{
  "type": "function",
  "name": "ask_hermes",
  "description": "Delegate to the real agent behind this voice. ...",
  "parameters": {
    "type": "object",
    "properties": {"task": {"type": "string", "description": "The user's request, self-contained ..."}},
    "required": ["task"]
  }
}
```

The `task` string is sent to Hermes as a single user message. Answers longer than 8,000 characters are truncated
before they are handed back to the voice model.

## Environment variables

### Secrets

| Variable | Required | Description |
|---|---|---|
| `OPENROUTER_API_KEY_<NAME>` | one of the two | OpenRouter key for persona `<NAME>`. Recommended: one key per persona, each with its own spend limit. |
| `OPENROUTER_API_KEY` | one of the two | Fallback used by personas that have no key of their own. |
| `HERMES_API_KEY_<NAME>` | **yes** | The `API_SERVER_KEY` of the persona's Hermes profile. No fallback: each Hermes profile has its own key. |

`<NAME>` is the persona's `name` upper-cased, with `-` replaced by `_`:
`assistant` → `OPENROUTER_API_KEY_ASSISTANT`, `my-bot` → `HERMES_API_KEY_MY_BOT`.

Note the suffix comes from the **persona name**, not from `hermes_profile`. Two personas (say, two voices) may
delegate to the same Hermes profile; each then needs its own `HERMES_API_KEY_<NAME>` holding the same value.

Empty values and the placeholders from `.env.example` (`sk-or-v1-...`, `<...>`) are treated as unset.

OpenRouter keys must have **Realtime access** and the **Global data region** enabled; otherwise the WebSocket
handshake is rejected with `403`.

### Service settings

| Variable | Default | Description |
|---|---|---|
| `HERMES_API_BASE` | `http://host.docker.internal:8642` | Base URL of the Hermes api_server (no trailing path). The sidecar calls `{HERMES_API_BASE}/p/{hermes_profile}/v1/chat/completions`. |
| `PORT` | `8787` | Port the sidecar listens on. If you change it under Docker Compose, change the `ports:` mapping too. |
| `HOST` | `0.0.0.0` | Bind address. Set `127.0.0.1` when running without Docker behind a local reverse proxy. |
| `PERSONAS_DIR` | `./personas` | Directory with persona YAML files. The Docker image sets `/app/personas` and Compose mounts `./personas` there. |
| `DEFAULT_PERSONA` | – | Persona preselected in the UI and used by `/ws` when no `persona` query parameter is given. |
| `MAX_SESSIONS` | `5` | Concurrent voice sessions the sidecar accepts. OpenRouter allows 5 per account. |
| `ALLOWED_ORIGINS` | – | Comma-separated extra origins (e.g. `https://voice.example.lan`) allowed to open `/ws`. Only needed when a reverse proxy changes the `Host` header. `*` disables the check (not recommended). |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Keys are never logged at any level. |
| `CLIENT_DIR` | `client/` next to the package | Directory with the web client. Set by the Docker image. |
| `OPENROUTER_REALTIME_URL` | `wss://openrouter.ai/api/alpha/realtime` | Realtime endpoint. Only change this for testing against a mock. |

## Model quirks

OpenRouter exposes several vendors behind one event schema (OpenAI Realtime GA), but they do not behave
identically. What hermes-voice does about it:

| Model | Quirk | Handling |
|---|---|---|
| `openai/gpt-realtime-2.1` | Requires `session.type: "realtime"` in `session.update`. | Always sent, for every model. |
| `x-ai/grok-voice`, `elevenlabs/*` | Ignore tools/instructions given per response. | Tools and instructions are only ever declared in `session.update`. |
| `google/gemini-live-*` | Ignores tools; rejects `response.cancel` (sending audio is the interrupt). | No tools are declared and `response.cancel` is not sent. **`ask_hermes` does not work** — the persona can chat but cannot reach Hermes. The UI says so. |
| `meta/muse-realtime-voice-*` | No function calling. | Same: no tools declared, UI warning. |
| any | May reject `response.cancel` / `output_audio_buffer.clear`, or report "no active response". | Those errors are expected, logged at DEBUG, and never end the session. Playback is stopped in the browser regardless. |
| any | Output events named `response.audio.delta` *or* `response.output_audio.delta` (same for transcripts). | Both spellings are accepted. |

Function calling is known to work on `openai/gpt-realtime-2.1`, `fish-audio/realtime-1-mini`, `x-ai/grok-voice`,
`qwen/qwen-audio-3.1-realtime-*` and `elevenlabs/realtime-v1-mini`. For anything else, run
`python scripts/probe.py <slug>` first: it tells you in a few seconds whether audio and tool calls work.

## OpenRouter Realtime limits

- 5 concurrent sessions per account.
- Sessions idle for 5 minutes are closed by OpenRouter.
- $0.50 spend hold per session.
- Models priced per minute/hour bill the full session duration, not just talk time.

## HTTP endpoints

| Endpoint | Description |
|---|---|
| `GET /` | The web client. `/?persona=<name>` preselects a persona. |
| `GET /api/personas` | `[{name, display_name, voice_model, delegate_tool, available, default, problem?}]`. `delegate_tool` is `null` when the model cannot call tools. Never contains keys or instructions. |
| `GET /healthz` | `200` + `{status, version, personas, personas_unavailable, active_sessions, max_sessions, uptime_s}`. No secrets. |
| `WS /ws?persona=<name>` | The audio bridge. Protocol: [architecture.md](architecture.md#wire-protocol-browser--sidecar). |
