# hermes-openrouter-live-voice

**Talk to your [Hermes Agent](https://github.com/NousResearch/hermes-agent) bots in real time — and interrupt them
whenever you like.**

hermes-openrouter-live-voice is a small sidecar service plus a LAN web page that gives any Hermes profile a live, bidirectional
voice conversation. Speech in, speech out, server-side voice activity detection, and true barge-in, using a
speech-to-speech model from [OpenRouter Realtime (alpha)](https://openrouter.ai/docs/guides/overview/multimodal/realtime).

The important design decision: **there is exactly one brain per persona — your Hermes profile.** The realtime
model is only the mouth and ears. Whenever you ask for something that needs real work, it calls a single function,
`ask_hermes`, which hands the request to the real Hermes profile. That profile runs its normal agent loop (tools,
terminal, code, cron, memory, skills — unchanged) and its answer is spoken back to you.

```
Browser (LAN web page)  ──WebSocket──►  hermes-openrouter-live-voice sidecar (Docker, Python)
   mic PCM16 24k ▲▼                        │
                                           ├─ Voice layer: OpenRouter Realtime WS
                                           │    wss://openrouter.ai/api/alpha/realtime?model=<slug>
                                           │    (OpenAI Realtime GA event schema; the "mouth & ears":
                                           │     server VAD, barge-in, speech in / speech out)
                                           │
                                           └─ Brain layer: function-calling delegate tool
                                                POST {HERMES_API_BASE}/p/{profile}/v1/chat/completions
                                                → the real Hermes profile runs its full agent loop
                                                  (tools, terminal, code, cron, memory, skills — unchanged)
```

- **Interrupt anytime.** Start talking and playback stops within a few hundred milliseconds; the model's
  response and any in-flight agent call are cancelled.
- **One conversation, one Hermes session.** Repeated `ask_hermes` calls in a voice session continue the same
  Hermes session, so the agent remembers what you just asked.
- **Keys stay on the server.** The browser never sees an API key.
- **Small.** Under 2,000 lines of Python (FastAPI, websockets, httpx), vanilla JS client, no build step.

> **Status:** early. OpenRouter Realtime is an alpha API and may change underneath this project.

## Contents

- [Prerequisites](#prerequisites)
- [Quickstart (about 15 minutes)](#quickstart-about-15-minutes)
- [Configuration reference](#configuration-reference)
- [Switching voice models](#switching-voice-models)
- [Choosing a voice model (cost table)](#choosing-a-voice-model-cost-table)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [Development](#development)
- More: [architecture](docs/architecture.md) · [configuration](docs/configuration.md) ·
  [deploying](docs/deploying.md) · [Hermes setup](docs/hermes-setup.md) ·
  [Home Assistant voice](docs/home-assistant.md) ·
  [OpenAI Realtime relay](docs/openai-realtime-relay.md)

## Prerequisites

1. **A working Hermes Agent install** with the gateway running and the **api_server enabled**, plus an
   `API_SERVER_KEY` for every profile you want to talk to. Step-by-step: [docs/hermes-setup.md](docs/hermes-setup.md).
2. **An OpenRouter API key with _Realtime access_ and the _Global_ data region.** Without both, OpenRouter
   answers `403` before the WebSocket even opens. Realtime also places a **$0.50 spend hold per session**, so the
   account needs credit.
3. **Docker** with Compose (or Python 3.13+ if you prefer to run it directly).
4. **A browser that is allowed to use the microphone.** Browsers only expose the mic on `https://` pages and on
   `http://localhost`. On the machine running Docker, `http://localhost:8787` just works. From other devices on
   your LAN you need HTTPS in front — a five-line reverse proxy config, see
   [docs/deploying.md](docs/deploying.md#https-required-for-other-devices).

## Quickstart (about 15 minutes)

### 1. Enable the Hermes API server (once)

On the machine running Hermes — full explanation in [docs/hermes-setup.md](docs/hermes-setup.md):

```bash
# for EACH profile you want to talk to (here: a profile called "assistant")
hermes -p assistant config set platforms.api_server.enabled true
echo "API_SERVER_KEY=$(openssl rand -hex 32)" >> ~/.hermes/profiles/assistant/.env   # its OWN key

hermes gateway restart        # required (or: sudo systemctl restart hermes-gateway.service)
```

Every profile needs a different key: `/p/<profile>/…` only accepts that profile's own `API_SERVER_KEY`.

Check it, using the key now stored in `~/.hermes/profiles/assistant/.env`:

```bash
curl -H "Authorization: Bearer <assistant's API_SERVER_KEY>" http://127.0.0.1:8642/p/assistant/v1/models
```

> **Docker reachability:** the container must be able to reach the API server. If Hermes listens on
> `0.0.0.0:8642` the defaults work; if it listens on `127.0.0.1` only, pick one of the options in
> [docs/hermes-setup.md](docs/hermes-setup.md#4-make-hermes-reachable-from-the-container) before you continue.

### 2. Configure hermes-openrouter-live-voice

```bash
git clone https://github.com/sanderkooger/hermes-openrouter-live-voice.git
cd hermes-openrouter-live-voice
cp .env.example .env
```

Edit `.env`:

```dotenv
OPENROUTER_API_KEY_ASSISTANT=sk-or-v1-...          # realtime access + Global region
HERMES_API_KEY_ASSISTANT=<assistant's API_SERVER_KEY>
HERMES_API_BASE=http://host.docker.internal:8642
```

The `_ASSISTANT` suffix is the persona's `name`, uppercased. The shipped example persona
([`personas/example.yaml`](personas/example.yaml)) is called `assistant` and delegates to the Hermes profile
`assistant`. Edit `hermes_profile`, `models` and `instructions` to taste, or copy the file to add
more personas (use `hermes_profile: default` for the default Hermes agent).

### 3. Run

```bash
docker compose up -d --build
docker compose ps            # should become "healthy"
```

Open **http://localhost:8787**, pick the persona (and, if you like, a voice model), press **Connect**, allow the microphone, and talk.
Try: *"What's on my schedule today?"* — you should hear "one moment", see *Asking the agent…* in the
transcript, and then hear your Hermes profile's answer. Talk over it to interrupt.

### 4. (Optional) Smoke-test a model without the sidecar

```bash
pip install websockets
OPENROUTER_API_KEY=sk-or-v1-... python scripts/probe.py fish-audio/realtime-1-mini --wav probe.wav
```

The probe opens a realtime session, checks that audio comes back, that the model calls a function tool and
speaks its result, and prints `PASS`/`FAIL` per check. It runs for a few seconds.

## Configuration reference

Everything is documented in [docs/configuration.md](docs/configuration.md). The short version:

**Persona file** (`personas/<anything>.yaml`, one per persona):

| Field | Required | Default | Meaning |
|---|---|---|---|
| `name` | yes | – | Lowercase id (`[a-z][a-z0-9_-]*`). Selects the env keys. |
| `display_name` | no | title-cased `name` | Label in the web UI. |
| `models` | one of these | – | List of switchable voice models: `{slug, label?, voice?, voices?, notes?}`. First entry is the default. |
| `voice_model` | one of these | – | OpenRouter realtime slug. Alone: the persona's only model. With `models`: which entry is the default. |
| `voice` | no | model default | Voice name; model specific. With `models`, a fallback for entries without their own `voice`. |
| `instructions` | yes | – | System prompt for the *voice* model. Must tell it to call `ask_hermes`. |
| `hermes_profile` | yes | – | Hermes profile to delegate to (`default` for the default agent). |
| `delegate_tool_name` | no | `ask_hermes` | Function name exposed to the voice model. |
| `delegate_timeout_s` | no | `300` | Max seconds for one delegate call. |
| `transcription_model` | no | unset | Enables user-speech transcripts, if the voice model supports it. |

**Environment** (`.env`):

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `OPENROUTER_API_KEY_<NAME>` | one of these | – | Persona's OpenRouter key. |
| `OPENROUTER_API_KEY` | one of these | – | Fallback key for personas without their own. |
| `HERMES_API_KEY_<NAME>` | yes | – | The Hermes profile's `API_SERVER_KEY`. |
| `HERMES_API_BASE` | no | `http://host.docker.internal:8642` | Hermes api_server address. |
| `PORT` | no | `8787` | Listen port. |
| `PERSONAS_DIR` | no | `./personas` (`/app/personas` in Docker) | Persona directory. |
| `DEFAULT_PERSONA` | no | – | Persona preselected in the UI. |
| `MAX_SESSIONS` | no | `5` | Concurrent voice sessions allowed. |
| `ALLOW_ADHOC_MODELS` | no | `false` | `true` lets a session use any OpenRouter realtime model, not only those in the persona's `models`. |
| `USAGE_LOG` | no | `data/usage.jsonl` | JSONL usage log (per session: model, duration, upstream-reported cost). `off` disables it. Mount a volume on `/app/data` to keep it across restarts; see **Usage & cost** below. |
| `ALLOWED_ORIGINS` | no | – | Extra browser origins allowed to open the WebSocket. |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |

`<NAME>` is the persona `name` uppercased with `-` replaced by `_` (`my-bot` → `MY_BOT`).

## Switching voice models

A persona is never locked to one model. The model is chosen **per voice session** — it is bound when the session
connects, so a switch takes effect on the next connect.

1. **In the persona file.** List the models you want to offer; the first is the default (or name the default with
   `voice_model`). Restart the sidecar after editing.

   ```yaml
   models:
     - slug: fish-audio/realtime-1-mini
       label: "Fish Realtime 1 Mini ($1.20/h)"
       voice: reese
     - slug: qwen/qwen-audio-3.1-realtime-flash
       label: "Qwen Audio Realtime Flash"
       voice: <a voice valid for that model>
   ```

   **Voice names differ per model**, so give each entry its own `voice` (omit it to use the model's default).

2. **In the web UI.** The model picker next to the persona picker lists the persona's models. Pick one and press
   **Connect**. Changing it during a conversation disconnects; press **Connect** again to continue with the new
   model. Models that cannot call tools are marked *no tools* — with those the bot can chat but cannot reach
   Hermes.

3. **Any OpenRouter realtime model (opt-in).** Set `ALLOW_ADHOC_MODELS=true` and a *Show all OpenRouter models*
   checkbox appears; it loads the live list of realtime models your key can use. Off by default, so that a
   visitor of the page cannot select an expensive model you did not configure.

4. **Directly (advanced).** `WS /ws?persona=<name>&model=<slug>[&voice=<name>]`. Without `model` the persona's
   default is used. A model outside the persona's list is refused unless `ALLOW_ADHOC_MODELS` is on.

To check a model before adding it: `python scripts/probe.py <slug>`.

**Voice style and labels.** A `voice_style:` line in the persona (e.g. *"Speak English with a refined British
accent."*) is seeded as a conversation message in every live session — some models (Gemini Live) follow the accent
from conversation text but not from system instructions. The web UI's *Accent / style hint* field sends the same
thing per session (`/ws?accent=…`). Per-voice labels for the picker go under a model entry with `voice_labels:`.

## Choosing a voice model (cost table)

Prices as published by OpenRouter **at the time of writing (December 2026)** — check the model pages before
relying on them. "Tools" means function calling works, which `ask_hermes` requires.

| Model | ~$/hour | Price | Tools (`ask_hermes`) | Notes |
|---|---|---|---|---|
| `qwen/qwen-audio-3.1-realtime-flash` | ~$0.06 (measured ~$0.05) | $0.93 in / $1.87 out per M audio tokens | ✅ | Cheapest by far. Multilingual by ear. |
| `google/gemini-3.8-live` | ~$0.2 | $3 in / $12 out per M audio tokens | ❌ | **Cannot reach Hermes.** Ignores tools, rejects `response.cancel`. |
| `google/gemini-live-1` | ~$0.2 | $3 in / $12 out per M audio tokens | ❌ | **Cannot reach Hermes.** Ignores tools, rejects `response.cancel`. |
| `microsoft/realtime-flash-1` | ~$0.33 | $4 in / $25 out per M audio tokens | not verified | Azure voices (`en-US-GuyNeural`, …). |
| `qwen/qwen-audio-3.1-realtime-plus` | ~$0.44 | $6.40 in / $24 out per M audio tokens | ✅ | Premium Qwen tier. |
| `meta/muse-realtime-voice-1.0` | $1.20 | $0.02 / min | ❌ | **Cannot reach Hermes.** Chat only. |
| `fish-audio/realtime-1-mini` | $1.20 | $1.20 / hour | ✅ | Full duplex, flat rate. |
| `openai/gpt-realtime-2.1` | ~$1.9 | $32 in / $64 out per M audio tokens | ✅ | Needs `session.type: "realtime"` (always sent). |
| `x-ai/grok-voice` | $4.80 | $0.08 / min | ✅ | Ignores per-response tools/instructions (not used here). |
| `elevenlabs/realtime-v1-mini` | $4.80 | $0.08 / min | ✅ | Ignores per-response tools/instructions (not used here). |
| `google/gemini-live-duplex-1` | $5.40 | $0.09 / min | ❌ | Audio-visual full duplex; same Gemini limits. |
| `microsoft/azure-realtime` | — | $32 in / $64 out per M audio tokens | not verified | Rejected our GA `session.update` voice shape. |
| `openai/gpt-live-1` / `gpt-live-1.2` | $3.00 | $0.05 / min | — | Not on the OpenAI-Realtime-compatible socket (separate `openai_live` protocol; WS connect returns 403). |

(~$/hour for token-priced models assumes ~50k audio-in + 5k audio-out tokens per hour — the same basis that puts `qwen-audio-3.1-realtime-flash` at ~$0.05, which matched the measured bill.)

Things that affect your bill:

- **Per-minute and per-hour models bill the whole time the session is open**, including silence. Press
  **Disconnect** (or close the tab) when you are done: the sidecar closes the OpenRouter socket immediately.
- OpenRouter closes sessions after **5 minutes idle** and allows **5 concurrent sessions per account**.
- Each session places a **$0.50 spend hold**.
- The Hermes profile's own model usage (the actual agent work) is billed wherever that profile's model is billed.

## Usage & cost (measure, then do the math)

Every voice session (browser `/ws` and the `/realtime` relay) and every
`/api/tts` / `/api/stt` call appends one line to `USAGE_LOG`
(default `data/usage.jsonl`): model, wall-clock duration, and — when the
provider sends OpenRouter's `openrouter.session.cost` event — its
`cost_dollars` and `duration_ms`. No extra API call is needed.

`GET /api/usage` aggregates the file per channel + model: sessions, total
time, total cost, and `cost_per_hour_usd = cost / (time / 3600)`. The web UI
has a collapsible **Usage & cost per hour** panel (same numbers as a table), and
`recent` in the JSON is the last 30 raw rows.

```bash
curl -s http://127.0.0.1:8787/api/usage | jq '.groups[] | {model, sessions, duration_s, cost_per_hour_usd}'
```

So a model's real $/hour can be recomputed from actual sessions instead of the
list-price estimate. (Per-minute/per-hour models also report a session cost
event; the rate then just confirms list price.)

## Home Assistant, turn based (Wyoming STT/TTS)

Two HTTP helpers turn a persona into speech-to-text and text-to-speech for a
Home Assistant Assist pipeline — same voice, same key, one service:

- `POST /api/tts` — `{"persona": "assistant", "text": "..."}` (optional `voice`) → raw
  24 kHz 16-bit mono PCM. Default model `qwen/qwen-audio-3.1-tts-flash` with the
  persona's voice (`voice: Emily_v3.1` in the persona YAML); override with
  `tts_model:`.
- `POST /api/stt?persona=assistant` — a WAV body → `{"text": "..."}`. Default model
  `qwen/qwen-audio-3.1-asr-flash`; override with `stt_model:`.

`python -m sidecar.wyoming_bridge --persona assistant --port 10310` speaks the Wyoming
protocol in front of those two endpoints (package `wyoming`, already a dependency).
In Home Assistant add a **Wyoming** integration pointed at `<host>:10310`: it shows
up as `stt.*` and `tts.*` entities you can select in an Assist pipeline. Run one
bridge process per persona.

## Any OpenAI-Realtime app (Kiosk Satellite, …)

The sidecar also speaks the **OpenAI Realtime API** shape on
`WS /realtime?persona=<name>`: point any OpenAI-Realtime client at it — for example
**Kiosk Satellite**'s OpenAI provider with a custom endpoint — and it drives the
persona: same instructions, same voice, `ask_hermes` routed to your Hermes profile.
The relay rewrites the client's session update (persona instructions plus the
client's own, the persona's voice, `ask_hermes` as the only tool) and handles the
tool calls itself. Full guide: [docs/openai-realtime-relay.md](docs/openai-realtime-relay.md).

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| UI: *"OpenRouter refused the realtime connection (403)"* | The key lacks **Realtime access** or the **Global** data region. Fix it in the OpenRouter key settings. Confirm with `scripts/probe.py`. |
| UI: *"OpenRouter rejected the API key (401)"* | Wrong or revoked key in `OPENROUTER_API_KEY_<NAME>` / `OPENROUTER_API_KEY`. Restart the container after editing `.env`. |
| UI: *"rate limiting (429)"* | More than 5 realtime sessions are open on the account. Close other tabs/sessions. |
| Persona shows *(unavailable)* | The message under the picker names the missing variable (e.g. `HERMES_API_KEY_ASSISTANT is not set`) or the invalid YAML field. Values still set to the `.env.example` placeholders count as unset. |
| Bot says *"I couldn't reach the agent just now"* | The sidecar cannot reach Hermes. `docker compose logs hermes-openrouter-live-voice` shows why. Usually Hermes is bound to `127.0.0.1` ([fix](docs/hermes-setup.md#4-make-hermes-reachable-from-the-container)), the gateway is not running, or `HERMES_API_BASE` is wrong. |
| Bot says *"…it rejected my credentials"* (log: `HTTP 401`) | `HERMES_API_KEY_<NAME>` is not that profile's `API_SERVER_KEY`. Each profile has its own key; the default agent's key is rejected on `/p/<profile>/`, and a profile with no key of its own is unreachable. Also restart the Hermes gateway after setting a key. |
| Log: `HTTP 404` from Hermes | `hermes_profile` is not a profile your gateway serves (Hermes: *Unknown or unconfigured profile*). Check the spelling and `hermes gateway status`. |
| Page says the browser will not allow microphone access | You opened it over plain `http://` on a LAN address. Use `http://localhost:8787` or put HTTPS in front ([how](docs/deploying.md#https-required-for-other-devices)). |
| Connected, but no audio from the bot | Check the tab is not muted and the right output device is selected. Run `scripts/probe.py <slug> --wav out.wav` to check the model produces audio with your key. Check `voice` is valid for the model (remove it to use the default). |
| Mic meter does not move | Wrong input device or OS-level mic permission. Check the browser's site settings. |
| The bot interrupts itself / hears its own voice (echo) | Speaker sound is leaking into the mic and triggers voice detection. Use headphones, lower the volume, or use a device with good echo cancellation. Browser echo cancellation is already requested. |
| Agent calls get cancelled mid-way | By design any detected speech (including coughs or background voices) is a barge-in and cancels the in-flight `ask_hermes`. Use headphones / a quieter room. |
| UI: *"Model … is not configured for persona …"* | The requested model is not in the persona's `models` list. Add it there, or set `ALLOW_ADHOC_MODELS=true`. |
| The bot never calls the agent, it just chats | The selected model does not support tools (marked *no tools* in the picker; see table), or the `instructions` do not tell it to call `ask_hermes`. |
| The bot reads out markdown or URLs | Tell the voice model, in `instructions`, to summarise the agent's answer in spoken language (see the example persona). |
| No user transcript in the UI | Expected unless `transcription_model` is set and supported by the model. Assistant transcripts depend on the model too. |
| WebSocket closes immediately behind a reverse proxy | The proxy is not forwarding the `Upgrade` headers, or it rewrites `Host` so the origin check fails (log: `rejected WebSocket from foreign origin`). Preserve `Host` or set `ALLOWED_ORIGINS`. |
| Session ends after a while of silence | OpenRouter's 5-minute idle timeout. Reconnect. |

Model quirks worth knowing are listed in [docs/configuration.md](docs/configuration.md#model-quirks).

## Security

Read this before exposing the service to anything but yourself.

- **hermes-openrouter-live-voice has no login.** Anyone who can open the page can talk to your Hermes profiles — which can run
  terminal commands and use every tool the profile has — and can spend your OpenRouter credit.
  **Keep it on a trusted LAN or VPN. Do not expose it to the internet without putting authentication in front**
  (reverse proxy with SSO/basic auth, Tailscale, etc.). See [docs/deploying.md](docs/deploying.md).
- **Keys are server-side only.** OpenRouter and Hermes keys live in `.env`, are read by the sidecar and are never
  sent to the browser, never written to logs (handshake logging is suppressed and log output is redacted), and
  never part of `/healthz` or `/api/personas`. Persona instructions are not exposed either.
- **`.env` is gitignored and excluded from the Docker build context.** Do not put keys in persona YAML files.
- **Cross-site protection.** The WebSocket only accepts browser connections whose `Origin` matches the host the
  page was served from (plus `ALLOWED_ORIGINS`), so a random website cannot drive your agent from your browser.
- **Voice is an untrusted input channel.** Whatever is said near the microphone — by anyone — becomes a task for
  your agent. Keep Hermes' own approval settings for dangerous actions in mind.
- **Use one OpenRouter key per persona** with a spending limit, so a mistake is bounded.
- The container runs as a non-root user with a read-only filesystem, no capabilities and `no-new-privileges`.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest -q                      # no network needed
cp .env.example .env           # fill in, then:
set -a && . ./.env && set +a
HERMES_API_BASE=http://127.0.0.1:8642 python -m sidecar.main
```

Layout:

```
sidecar/realtime.py   OpenRouter realtime protocol (GA schema): event builders, parser, WS client
sidecar/delegate.py   Hermes api_server client (session continuity, cancellable, never raises)
sidecar/pipeline.py   per-connection orchestration + barge-in logic
sidecar/config.py     persona YAML + env resolution
sidecar/main.py       FastAPI app: /, /ws, /api/personas, /api/realtime-models, /api/tts, /api/stt, /healthz
sidecar/wyoming_bridge.py  Wyoming STT/TTS bridge (Home Assistant Assist, turn based)
sidecar/relay.py      OpenAI Realtime protocol relay (WS /realtime, for kiosk-style clients)
client/               vanilla JS web client (AudioWorklet capture, scheduled playback)
scripts/probe.py      standalone OpenRouter realtime smoke probe
```

## License

MIT — see [LICENSE](LICENSE).
