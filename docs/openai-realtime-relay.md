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
   - **tools** = `ask_hermes` plus the client's own tools: Kiosk Satellite's local
     `end_conversation` ("call it when the user says goodbye … or asks you to stop
     listening") and, with its Tools setting on Home Assistant, its Home Assistant
     MCP tools. Calls to the client's tools are forwarded to the client, which runs
     them and sends the `function_call_output`; `ask_hermes` is the relay's own and
     is never shown to the client;
   - **turn detection** = kept, but `create_response` is forced to `true` and
     `interrupt_response` to `false`: Qwen (Alibaba Model Studio, which OpenRouter
     fronts) never finishes a turn when a client uses OpenAI's userTurn mode
     (`create_response: false`) — no `speech_stopped`, no answer, and its own
     `response.create` is refused with `invalid_value`. `interrupt_response: false`
     keeps Qwen from interrupting itself on echo while Kiosk Satellite keeps the
     microphone open during playback — the kiosk's own barge-in still arrives as a
     `response.cancel`. For Qwen the quirks' slow VAD floor is enforced too
     (`silence_duration_ms` ≥ 1200, `prefix_padding_ms` ≥ 500): at the kiosk's
     500 ms window Qwen cut every sentence mid-thought (a client value above the
     floor is kept). The VAD `threshold` stays at the provider default — a 0.65
     floor cut sentences off; background noise is left to the relay's noise gate.
     A client that turns detection off (`turn_detection: null`)
     gets the same server VAD;
   - `audio.input.transcription` is removed: OpenRouter refuses it during the alpha
     (Qwen still sends its own `conversation.item.input_audio_transcription.*` events);
   - everything else (format, silence durations, speed, …) passes through.

   A later, partial `session.update` (Kiosk Satellite sends one to switch its turn
   detection) only has the fields it carries rewritten; the instructions of the first
   one stay.
3. Client events the provider cannot take are absorbed. The provider's VAD now
   answers every turn itself, so the relay decides which `response.create` goes out:
   - a `response.create` with per-response `instructions` (Kiosk Satellite's
     `speak()`, used for HA `start_conversation` start messages) is converted into a
     system item plus a plain `response.create`, sent once no response is running;
   - a plain `response.create` (Kiosk Satellite's turn cue after `speech_stopped`) is
     dropped while a response is running, and dropped when the turn it cues was
     already answered (the kiosk re-asks after `response.done` when it saw
     `response.created` before its `speech_stopped` — that cue would answer the same
     utterance twice). After the client cancels an answer its re-ask goes out. Right after `speech_stopped`, or right after
     a `response.create` of the relay's own, it is held back until the expected
     `response.created` arrives (then dropped: the turn is answered) or 3 s pass
     without one (then forwarded). Otherwise it is forwarded. Qwen refuses a second
     `response.create` with `invalid_value`, or answers the turn twice;
   - `response.cancel` is forwarded only while a response is active (the forced VAD
     ends the answer itself on barge-in, so the kiosk's own cancel is usually
     redundant and Qwen would refuse it). One that arrives within a second of the
     VAD's answer to a new turn starting, with no speech since, is dropped: it was
     meant for the answer before and would silence the new one;
   - `conversation.item.delete` / `.retrieve` are dropped (OpenRouter answers
     `invalid_value`, param `conversation.item.delete`). `.delete` is also how
     Kiosk Satellite drops speech it judged not the user (its own echo while **Talk
     over answers** is on): Qwen ignores the delete and answers the echo anyway, so
     the relay cancels that auto answer (within 2 s of the delete, when the running
     answer was not interrupted by that speech) and keeps its events from the
     client;
   - provider errors for `response.cancel`, `conversation.item.truncate` and
     `input_audio_buffer.speech_stopped` are swallowed because they only come from
     those races and the relay already acted on the intent.
4. Streams audio both ways untouched (`input_audio_buffer.append`, audio deltas),
   except a noise gate on the incoming side: once there is a little history, chunks
   below 2× the room's noise floor (a low percentile of the last seconds) are sent
   as silence — Qwen's VAD otherwise answers background noise as an empty turn
   ("I'm here. What can I do for you?" to nothing). Speech passes untouched;
   `NOISE_GATE=0` disables it.
   The relay logs what the model heard and said (`heard: …` on the user
   transcription completed event, `said: …` on the answer transcript done event) so
   the sidecar log shows each turn's text.
5. When the model calls `ask_hermes`, the relay answers it: it calls Hermes
   (`/p/<hermes_profile>/v1/chat/completions`) and returns the result as
   `function_call_output` plus a `response.create`. Those tool-call events are
   swallowed — the client never sees the tool, so it must not define an `ask_hermes`
   tool itself. A call to one of the client's own tools is forwarded untouched.
   `end_conversation` (Kiosk Satellite's local tool, which the relay's tool list
   would otherwise drop) is offered by the relay, and when the model calls it the
   relay forwards the call to the client untouched: the kiosk's own toolbox runs it
   and the kiosk ends the conversation itself (a clean end — closing the socket made
   it show a "connection closed" error). Saying "goodbye" or "stop listening" ends
   the conversation.
6. While Hermes works, the client is kept inside a response. Kiosk Satellite ends a
   conversation after a few quiet seconds (its *idle seconds*, 10 by default) unless a
   response is open, and it cannot see the relay's tool call. So after the
   `response.done` of the response that called the tool, the relay sends a
   `response.created` of its own (id `resp_relay_tool_<n>`, no output). The
   `response.created` of the real answer takes its place; if the Hermes call is
   cancelled or no answer starts, the relay ends it with a `response.done`.
7. If the client interrupts (`response.cancel`), pending Hermes calls are cancelled
   and settled so the model does not answer a stale task. With the placeholder open,
   Kiosk Satellite sends that cancel when the user talks over the wait.

### Gemini Live (`google/gemini-*`)

Gemini Live speaks a slightly different dialect over the same schema. For those models the relay:

- **drops `response.cancel` and `conversation.item.truncate`** — Gemini answers
  `unsupported_event` to both, and interrupts itself when it hears new audio. A
  client cancel still counts as a barge-in signal: it opens the microphone.
- **mutes the microphone while an answer plays** (chunks go out as silence): with
  *Talk over* on the kiosk streams its own echo, and Gemini would interrupt herself
  on it. Echo levels are sampled per answer.
- **opens the microphone on a voice barge-in**: three chunks at or above
  `max(1200 RMS, 3× the echo median of this answer)` (Kiosk Satellite's talk-over
  rule; `GEMINI_BARGE_LEVEL` overrides the floor). The held-back audio (about a
  second) is flushed first, then live audio flows, so Gemini hears the user and
  interrupts itself. The mic stays open across the next `response.created` until
  0.6 s of quiet (`GEMINI_LISTEN_HOLD_S`) — otherwise the tail of the sentence is
  cut off.
- swallows `invalid_item` "unknown or already resolved call_id" errors from a
  `function_call_output` sent for a call from an already-interrupted response.

Gemini also ignores turn-detection tuning (`silence_duration_ms`, …) — its own VAD
decides — and refuses `response.create`; tools work and `ask_hermes` works. When
the session uses a `voice_style`, the relay seeds it as a conversation message
right after the first `session.update` (Gemini follows accent cues from conversation
text, not from system instructions).

### Known limits with Kiosk Satellite

- **The kiosk no longer decides whose speech counts.** Its OpenAI provider keeps the
  microphone open while the answer plays and relies on `interrupt_response: false` to
  ignore the answer's own echo — the relay now keeps it `false`, so the answer is not
  interrupted by echo; the kiosk's own talk-over still cancels through
  `response.cancel`. The provider's VAD does answer whatever it hears after the answer
  ends, so a kiosk with weak echo cancellation can still talk to itself. Lower the
  volume or raise the provider's VAD threshold if that happens.
- **Manual turns (Ground Control following a speaker) are not honoured**: the server
  VAD takes the turns there too, and the kiosk's `input_audio_buffer.commit` passes
  through as is.
- **`end_conversation` does not exist for the model.** The kiosk's default
  instructions mention it, the tool list is `ask_hermes` only; a call to it is answered
  "Unknown tool". The conversation ends on the kiosk's own silence timeout.

## Kiosk Satellite setup

On the kiosk: **Settings → Voice Satellite → Realtime → OpenAI → Configure**

| Field | Value |
|---|---|
| API key | anything, or leave empty (the relay does not check it) |
| Endpoint | `ws://<sidecar-host>:8787/realtime?persona=<persona-name>` |
| Model | any value — the persona's model is used; the app appends `&model=<value>` which the relay ignores when `persona=` is set (without `persona=` it is used only if it names a persona, else `DEFAULT_PERSONA`) |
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
straight through. Audio is PCM16 mono 24 kHz. Expect the `resp_relay_tool_<n>`
placeholder responses described above while a tool call runs.

## Multiple personas

Give each client the persona it should talk to in the URL
(`?persona=assistant`, `?persona=anna`, …). `?model=<persona-name>` also works when a
client cannot set a query parameter of its own name — the relay reads `persona` first
and falls back to `model`. A `model` that is not a persona (Kiosk Satellite appends
`model=gpt-realtime` to an endpoint without one) selects `DEFAULT_PERSONA` when that
is set.

## Security

The relay has no authentication, like the rest of the sidecar (LAN / tunnel use).
Expose the sidecar port only where you trust the network.

Browser pages are held to the same origin check as `/ws`: a connection with an
`Origin` header must come from the sidecar's own host or from `ALLOWED_ORIGINS`.
Native apps such as Kiosk Satellite send no `Origin` and are not affected.
