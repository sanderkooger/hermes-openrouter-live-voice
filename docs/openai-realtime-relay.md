# OpenAI Realtime relay: use a persona from any OpenAI-Realtime app

Besides the built-in web page, the sidecar exposes each persona over the **OpenAI
Realtime API** shape at:

```
ws://<sidecar-host>:8787/realtime?persona=<persona-name>
```

That means any app built for OpenAI's Realtime API — most notably **Kiosk Satellite**
(the Android kiosk / voice-satellite app) using its OpenAI provider with a custom
endpoint — can run a live conversation with your Hermes persona: same instructions,
same voice, same `ask_hermes` tool routed to your Hermes profile.

## What the relay does

1. Opens the persona's normal OpenRouter realtime session (the same model, key and
   settings the web page uses).
2. When the client sends its `session.update`, the relay rewrites it:
   - **instructions** = the persona's instructions, plus the client's own instructions
     appended (Kiosk Satellite sends its kiosk name and area there);
   - **voice** = the persona's voice;
   - **tools** = `ask_hermes` only (any tool list the client sent is replaced);
   - **turn detection** = kept, but `create_response` and `interrupt_response` are forced
     to `true`: Qwen (Alibaba Model Studio, which OpenRouter fronts) never finishes a
     turn when a client uses OpenAI's userTurn mode (`create_response: false`) — no
     `speech_stopped`, no answer, and its own `response.create` is refused with
     `invalid_value`;
   - `audio.input.transcription` is removed: OpenRouter refuses it during the alpha
     (Qwen still sends its own `conversation.item.input_audio_transcription.*` events);
   - everything else (format, silence durations, speed, …) passes through.
3. Client events the provider cannot take are absorbed: a `response.create` with
   per-response `instructions` (Kiosk Satellite's `speak()`, used for HA
   `start_conversation` start messages) is converted into a system item plus a plain
   `response.create`; a plain `response.create` is forwarded only when no response is
   active (Kiosk Satellite's userTurn re-ask after it cancelled a just-started answer —
   Qwen accepts it then, and refuses it while a response is running);
   `response.cancel` is forwarded only while a response is active (the forced VAD ends
   the answer itself on barge-in, so the kiosk's own cancel is usually redundant and
   Qwen would refuse it); `conversation.item.delete` / `.retrieve` are dropped
   (OpenRouter answers `invalid_value`, param `conversation.item.delete`); provider
   errors for `response.cancel`, `conversation.item.truncate` and
   `input_audio_buffer.speech_stopped` are swallowed because they only come from those
   races and the relay already acted on the intent.
3. Streams audio both ways untouched (`input_audio_buffer.append`, audio deltas).
4. When the model calls `ask_hermes`, the relay answers it: it calls Hermes
   (`/p/<hermes_profile>/v1/chat/completions`) and returns the result as
   `function_call_output` plus a `response.create`. Those tool-call events are
   swallowed — the client never sees the tool, so it must not define an `ask_hermes`
   tool itself.
5. If the client interrupts (`response.cancel`), pending Hermes calls are cancelled
   and settled so the model does not answer a stale task.

## Kiosk Satellite setup

On the kiosk: **Settings → Voice Satellite → Realtime → OpenAI → Configure**

| Field | Value |
|---|---|
| API key | anything, or leave empty (the relay does not check it) |
| Endpoint | `ws://<sidecar-host>:8787/realtime?persona=<persona-name>` |
| Model | any value — the persona's model is used; the app appends `&model=<value>` which the relay ignores when `persona=` is set |
| Voice | any value — the persona's voice wins |

Then **Save & Validate** (the kiosk connects once; the relay answers, so it
validates), and pick **OpenAI Realtime** (or whatever the provider row is called) as
**Assistant 1** for your wake word.

Set **Tools** to **None** in the kiosk's Realtime settings: the relay supplies
`ask_hermes` itself; Home Assistant MCP tools in the kiosk would be replaced anyway.

The kiosk's own **Realtime Instructions** (Settings → Realtime → Instructions) are
appended to the persona's instructions, so you can add kiosk-specific context there
without touching the persona file.

## Any other OpenAI-Realtime client

Point the client at the same URL with a valid `persona=` query. The relay accepts:
`session.update` (rewritten as above), `input_audio_buffer.append/commit/clear`,
`response.create/cancel`, `conversation.item.*` and passes all events it does not own
straight through. Audio is PCM16 mono 24 kHz.

## Multiple personas

Give each client the persona it should talk to in the URL
(`?persona=assistant`, `?persona=anna`, …). `?model=<persona-name>` also works when a
client cannot set a query parameter of its own name — the relay reads `persona` first
and falls back to `model`.

## Security

The relay has no authentication, like the rest of the sidecar (LAN / tunnel use).
Expose the sidecar port only where you trust the network.
