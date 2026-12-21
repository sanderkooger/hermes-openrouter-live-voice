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
models:
  - slug: fish-audio/realtime-1-mini
    label: "Fish Realtime 1 Mini ($1.20/h)"
    voice: reese
  - slug: qwen/qwen-audio-3.1-realtime-flash
    label: "Qwen Audio Realtime Flash"
# or, for a single model:  voice_model: fish-audio/realtime-1-mini  +  voice: reese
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
| `models` | list | one of `models` / `voice_model` | – | The voice models this persona can use; see [Voice models](#voice-models-models). |
| `voice_model` | string | one of `models` / `voice_model` | – | OpenRouter realtime model slug (`vendor/model`). Without `models`: the persona's only model. With `models`: selects the default entry and must be one of its slugs. |
| `voice` | string | no | omitted → model default | Voice name, sent as `audio.output.voice`. Names are model specific. With `models`, it is only a fallback for entries that have no `voice` of their own. |
| `instructions` | string | yes | – | System prompt of the **voice model**. See below. |
| `hermes_profile` | string | yes | – | Hermes profile the delegate tool talks to. `default` = the default agent. Characters `[A-Za-z0-9._-]`. |
| `delegate_tool_name` | string | no | `ask_hermes` | Name of the function declared to the voice model. If you change it, change it in `instructions` too. |
| `delegate_timeout_s` | number | no | `300` | Read timeout for one delegate call (1–3600). Agent loops can be slow. |
| `transcription_model` | string | no | unset | If set, sent as `audio.input.transcription.model` to request transcripts of the user's speech. Support and accepted values depend on the voice model; leave unset if unsure. |
| `tts_model` | string | no | `qwen/qwen-audio-3.1-tts-flash` | Model used by `POST /api/tts` (turn-based TTS for the Wyoming bridge). Any OpenRouter speech model; e.g. `google/gemini-3.8-flash-tts`, whose voices include the extended library (`Zephyr`, `en-gb-commercial-1`, …) and regional accents. |
| `tts_voice` | string | no | the persona's `voice` | Voice used by `POST /api/tts` when the request carries none. Set it when the TTS model's voice names differ from the live model's (e.g. `Zephyr` or `en-gb-commercial-1` for Gemini TTS). |
| `stt_model` | string | no | `qwen/qwen-audio-3.1-asr-flash` | Model used by `POST /api/stt` (turn-based STT for the Wyoming bridge). Any OpenRouter transcription model, e.g. `google/gemini-3.5-transcribe`. |
| `voice_style` | string | no | unset | Speaking style (accent, register) seeded as a conversation message right after the first `session.update` in live sessions (web and relay). Gemini Live follows that far better than the system instructions — the accent is there from the first sentence instead of only after a tool round-trip. |
| `turn_detection` | mapping | no | per-model default | Overrides `audio.input.turn_detection` (GA fields: `type: server_vad` or `semantic_vad`, plus `threshold`, `prefix_padding_ms`, `silence_duration_ms`, `create_response`, `interrupt_response`, `eagerness`). Qwen models default to a slower VAD (`silence_duration_ms: 1200`, `prefix_padding_ms: 500`) because the bare default ends turns mid-sentence. A `models` entry may carry its own `turn_detection` to override this. |

### Voice models (`models`)

A persona can offer several voice models. The model is chosen per voice session (in the UI, or with
`/ws?model=`); see [Switching voice models](../README.md#switching-voice-models).

```yaml
voice_model: qwen/qwen-audio-3.1-realtime-flash   # optional: which entry is the default
models:
  - slug: fish-audio/realtime-1-mini
    label: "Fish Realtime 1 Mini ($1.20/h)"
    voice: reese
    notes: "Full duplex, flat hourly price"
  - slug: qwen/qwen-audio-3.1-realtime-flash
    label: "Qwen Audio Realtime Flash"
    voices: [<voice-a>, <voice-b>]
```

| Entry field | Type | Required | Description |
|---|---|---|---|
| `slug` | string | yes | OpenRouter realtime model slug (`vendor/model`). Must be unique within the list. |
| `label` | string | no | Text shown in the model picker. Defaults to the slug. Put the price here if you like. |
| `voice` | string | no | Voice for this model. Overrides the persona-level `voice`. |
| `voices` | list of strings | no | Several voice names valid for this model. With two or more, the UI shows a voice picker. If `voice` is not set, the first one is used. |
| `voice_labels` | mapping | no | Optional labels for the voice picker: `{voice name: label}`, e.g. `en-gb-commercial-1: "Winchester English, female"`. Voices without a label show as the raw name. |
| `notes` | string | no | Free text, shown as a tooltip on the model picker. |

Rules:

- `models`, if present, needs at least one entry and no duplicate slugs. Unknown keys are rejected.
- **Default model:** the entry whose slug equals `voice_model` if that is set, otherwise the first entry.
  A `voice_model` that is not in the list is an error.
- **Voice of an entry:** its `voice`; else the first of its `voices`; else the persona-level `voice`; else none
  (the model's default voice). **Voice names are model specific — give each entry its own `voice`** rather than
  relying on the persona-level fallback.
- A persona with neither `models` nor `voice_model` is rejected.
- Without `models`, behaviour is exactly as before: one model (`voice_model`) with `voice`.
- Entries whose model cannot call tools (`google/gemini-live-*`, `meta/muse-*`) are allowed, flagged
  `tools_supported: false`, and marked *no tools* in the UI. In a session with such a model the delegate tool is
  not registered, so the bot can chat but cannot reach Hermes.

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
| `ALLOW_ADHOC_MODELS` | `false` | When truthy (`1`, `true`, `yes`, `on`), a voice session may use **any** well-formed OpenRouter model slug via `/ws?model=`, not just the persona's `models`, and the UI offers a *Show all OpenRouter models* checkbox. Leave it off on shared networks: it lets anyone who can open the page pick an expensive model. Ad-hoc models get no configured voice (the model's default, unless `?voice=` is given). |
| `ALLOWED_ORIGINS` | – | Comma-separated extra origins (e.g. `https://voice.example.lan`) allowed to open `/ws`. Only needed when a reverse proxy changes the `Host` header. `*` disables the check (not recommended). |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Keys are never logged at any level. |
| `CLIENT_DIR` | `client/` next to the package | Directory with the web client. Set by the Docker image. |
| `OPENROUTER_REALTIME_URL` | `wss://openrouter.ai/api/alpha/realtime` | Realtime endpoint. Only change this for testing against a mock. |

## Model quirks

OpenRouter exposes several vendors behind one event schema (OpenAI Realtime GA), but they do not behave
identically. What hermes-openrouter-live-voice does about it:

| Model | Quirk | Handling |
|---|---|---|
| `openai/gpt-realtime-2.1` | Requires `session.type: "realtime"` in `session.update`. | Always sent, for every model. |
| `x-ai/grok-voice`, `elevenlabs/*` | Ignore tools/instructions given per response. | Tools and instructions are only ever declared in `session.update`. |
| `google/gemini-live-*` | Ignores tools; rejects `response.cancel` (sending audio is the interrupt). | No tools are declared and `response.cancel` is not sent. **`ask_hermes` does not work** — the persona can chat but cannot reach Hermes. The UI says so. |
| `google/gemini-3.x-live` (e.g. `google/gemini-3.8-live`) | Can call tools, but cannot cancel or truncate a response (`unsupported_event`); interrupts itself when it hears speech; ignores turn-detection tuning and `response.create`. | `response.cancel` / `conversation.item.truncate` are dropped. While an answer plays the microphone is muted (her own echo would interrupt her); 3 chunks at or above `max(1200 RMS, 3× the echo median of this answer)` open it again (voice barge-in, `GEMINI_BARGE_LEVEL` overrides the floor) and the held-back audio is flushed first — new audio is what interrupts Gemini. The mic stays open across the next `response.created` until 0.6 s of quiet (`GEMINI_LISTEN_HOLD_S`). See [the relay doc](openai-realtime-relay.md#gemini-live-googlegemini-). |
| `meta/muse-realtime-voice-*` | No function calling. | Same: no tools declared, UI warning. |
| any | May reject `response.cancel` / `output_audio_buffer.clear`, or report "no active response". | Those errors are expected, logged at DEBUG, and never end the session. Playback is stopped in the browser regardless. |
| any | Output events named `response.audio.delta` *or* `response.output_audio.delta` (same for transcripts). | Both spellings are accepted. |

Function calling is known to work on `openai/gpt-realtime-2.1`, `fish-audio/realtime-1-mini`, `x-ai/grok-voice`,
`qwen/qwen-audio-3.1-realtime-*`, `google/gemini-3.8-live` and `elevenlabs/realtime-v1-mini`. For anything else, run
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
| `GET /api/personas` | `[{name, display_name, voice_model, delegate_tool, available, default, allow_adhoc, models, problem?}]`. `voice_model` and `delegate_tool` describe the default model (`delegate_tool` is `null` when it cannot call tools). `models` is the ordered list `[{slug, label, voice, voices, voice_labels, notes, default, tools_supported}]`. `allow_adhoc` mirrors `ALLOW_ADHOC_MODELS`. Never contains keys or instructions. |
| `GET /api/realtime-models?persona=<name>` | The realtime models available to that persona's OpenRouter key: `{"data": [{id, name, pricing, tools_supported}], "cached": bool}`. See below. |
| `GET /healthz` | `200` + `{status, version, personas, personas_unavailable, active_sessions, max_sessions, uptime_s}`. No secrets. |
| `POST /api/tts` | `{"persona": "<name>", "text": "…"}` (optional `voice`) → raw 24 kHz 16-bit mono PCM. Uses the persona's `tts_model` / `tts_voice`. |
| `POST /api/stt?persona=<name>` | A WAV body → `{"text": "…"}`. Uses the persona's `stt_model`. |
| `GET /api/usage` | Aggregated `usage.jsonl` per channel + model (sessions, duration, upstream cost, cost per hour). |
| `WS /ws?persona=<name>[&model=<slug>][&voice=<name>][&accent=<hint>]` | The audio bridge. Protocol: [architecture.md](architecture.md#wire-protocol-browser--sidecar). |
| `WS /realtime?persona=<name>[&model=<slug>]` | OpenAI-Realtime relay for any OpenAI-Realtime client; see [openai-realtime-relay.md](openai-realtime-relay.md). |

### `WS /ws` query parameters

| Parameter | Description |
|---|---|
| `persona` | Persona name. Falls back to `DEFAULT_PERSONA`. |
| `model` | Voice model slug for this session. Omitted → the persona's default. A slug from the persona's `models` is always accepted. Any other slug is accepted only with `ALLOW_ADHOC_MODELS` on (and only if it is a well-formed `vendor/model` slug); otherwise the socket answers `{"type":"error","message":"Model <slug> is not configured for persona <name>.","fatal":true}` and closes without opening an OpenRouter session. |
| `voice` | Voice name for this session. Used if it looks like a voice name (letters, digits, `. _ : / -`, max 64 chars); otherwise ignored in favour of the model entry's voice. |
| `accent` | Speaking-style hint ("posh British", "slow and calm"). Appended to the instructions **and** seeded as a conversation message — some models (Gemini Live) only follow the accent from conversation text. Overrides the persona's `voice_style` for this session. |

### `GET /api/realtime-models`

A server-side proxy of OpenRouter's `GET /api/alpha/realtime/models` (same host as `OPENROUTER_REALTIME_URL`,
over HTTPS), called with the persona's OpenRouter key so the browser never sees it. It feeds the *Show all
OpenRouter models* checkbox.

- Only registered, available personas are accepted; anything else is `404`. The URL called is fixed, so this
  cannot be used as an open proxy.
- Successful responses are cached in memory for 5 minutes per persona.
- If OpenRouter cannot be reached or answers with an error, the endpoint returns `502` with
  `{"error": "…"}`. This is non-fatal: the UI just keeps the configured models.
- `tools_supported` is the sidecar's own knowledge (`false` for `google/gemini-live-*` and `meta/muse-*`, `true`
  otherwise) — it is **not** reported by OpenRouter. For a model you have not used before, verify with
  `scripts/probe.py`.
- The list only tells you what exists. Whether `/ws` accepts a model is decided by the persona's `models` and
  `ALLOW_ADHOC_MODELS`.
