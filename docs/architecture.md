# Architecture

## Overview

```
┌────────────────────────┐        ┌──────────────────────────────────────────┐        ┌───────────────────────┐
│ Browser (client/)      │        │ hermes-voice sidecar (sidecar/)          │        │ OpenRouter Realtime   │
│                        │  WS    │                                          │  WS    │ (alpha)               │
│ mic → AudioWorklet     │ /ws    │  main.py      FastAPI, /ws endpoint      │        │ speech-to-speech      │
│   resample → PCM16 24k ├───────►│  pipeline.py  VoiceSession  ─────────────┼───────►│ model: server VAD,    │
│                        │ binary │               + TurnState (barge-in)     │ JSON   │ turn taking, voice    │
│ playback queue  ◄──────┤◄───────┤  realtime.py  GA event builders/parser   │◄───────┤                       │
│ transcript, mic meter  │ +JSON  │                                          │        └───────────────────────┘
└────────────────────────┘        │  delegate.py  HermesDelegate             │
                                  │        │  (one per connection)           │        ┌───────────────────────┐
                                  └────────┼─────────────────────────────────┘  HTTP  │ Hermes api_server     │
                                           └───────────────────────────────────────►  │ /p/<profile>/v1/      │
                                              POST chat/completions                   │   chat/completions    │
                                              X-Hermes-Session-Id continuity          │ full agent loop       │
                                                                                      └───────────────────────┘
```

There are two layers, deliberately kept apart:

- **Voice layer** — an OpenRouter realtime model. It listens, detects when you start and stop speaking, speaks,
  and handles interruptions. It is a speech-to-speech model, *not* a second assistant.
- **Brain layer** — your Hermes profile. Exactly one LLM brain per persona. The voice model reaches it through a
  single function, `ask_hermes(task)`.

## Data flow of one exchange

1. The browser captures the microphone, resamples to 24 kHz mono PCM16 in an AudioWorklet and sends 40 ms
   binary WebSocket frames.
2. The sidecar wraps each frame as `input_audio_buffer.append` (base64) and forwards it upstream.
3. The model's **server VAD** decides when you have finished and starts a response.
4. For small talk the model just answers: `response.output_audio.delta` events are base64-decoded and relayed to
   the browser as binary frames, which are scheduled for gapless playback.
5. For real work the model emits a function call (`response.function_call_arguments.done`, name `ask_hermes`).
   The sidecar:
   1. tells the browser (`{"type":"tool_call","status":"started"}`),
   2. `POST`s the task to `{HERMES_API_BASE}/p/{profile}/v1/chat/completions` in a background task,
   3. sends the answer back as `conversation.item.create` → `function_call_output`,
   4. waits until the response that issued the call has finished (`response.done`), then sends
      `response.create`, and the model speaks the answer.
6. The `X-Hermes-Session-Id` response header is remembered for this connection and sent with the next delegate
   call, so the Hermes profile sees one continuous conversation.

## Barge-in mechanics

Barge-in is driven by the upstream model's server VAD, so there is one authority on "the user is speaking".

When `input_audio_buffer.speech_started` arrives, the sidecar does this, in order:

1. **Browser first.** Sends `{"type":"speech_started"}`. The client stops every playing and scheduled audio
   source at once and flushes its queue. This is the latency-critical step and needs one WebSocket message.
2. **Mute the interrupted response.** `TurnState` marks the active response as cancelled. Audio and transcript
   deltas that are already in flight for it ("late deltas") are dropped until a new response starts. Deltas are
   matched by `response_id` when the model provides one, and by a mute flag otherwise.
3. **Cancel the delegate.** If an `ask_hermes` HTTP request is in flight, its task is cancelled, which aborts the
   request. The dangling function call is settled with a short "cancelled by the user" output (without
   `response.create`), so the model's conversation state stays valid.
4. **Tell the model.** If a response is in progress, send `response.cancel` and `output_audio_buffer.clear`.
   Both are best-effort: some models reject one or both, some have already auto-cancelled and reply "no active
   response". These errors are recognised and ignored. For `google/gemini-live-*`, `response.cancel` is not sent
   at all — for that model, the incoming audio is the interrupt.

Your microphone audio is never paused, so the new utterance reaches the model regardless of what it thought of
the cancel.

When no response is in progress (for example the model already finished generating but the browser is still
playing buffered audio), only steps 1 and 3 happen: nothing needs cancelling upstream.

The decision logic lives in `TurnState` (`sidecar/pipeline.py`), a small synchronous class with no I/O,
covered by `tests/test_protocol.py`.

**Known limitations**

- Any detected speech is a barge-in. A cough or a second voice in the room cancels a running agent call.
- If speaker output leaks into the microphone, the model can interrupt itself. The client requests the browser's
  echo cancellation; headphones are the reliable fix.
- After an interruption the model's own record of what it said is not truncated to what you actually heard.

## Session lifecycle and billing

- One browser WebSocket = one upstream realtime WebSocket = one `VoiceSession` = one `HermesDelegate`.
- `VoiceSession.run()` runs two pumps (browser→upstream, upstream→browser). When either side ends, its
  `finally` block **closes the upstream socket first**, then cancels the other pump and any delegate task.
  Closing the tab, pressing Disconnect, or losing the network therefore ends the OpenRouter session — which
  matters because per-minute models bill for the whole session.
- If the upstream closes (idle timeout, error), the browser is told and its socket is closed.
- The sidecar refuses more than `MAX_SESSIONS` concurrent sessions.

## Failure handling

| Failure | Behaviour |
|---|---|
| Hermes unreachable, timeout, 4xx/5xx, empty answer | `HermesDelegate.ask()` never raises. It returns a short apology ("I couldn't reach the agent just now.") as the tool output; the model says it; the session continues. Details go to the log. |
| Stored Hermes session rejected (404/409) | The session id is dropped and the call retried once as a new session. |
| Unexpected exception in the delegate | Caught in the pipeline; same apology. |
| Non-fatal upstream `error` event | Shown as a small note in the transcript; session continues. |
| OpenRouter handshake rejected | Mapped to a readable message (401 key, 403 realtime access/region, 429 limits) shown in the UI. |

## Wire protocol (browser ⇄ sidecar)

`WS /ws?persona=<name>`

**Binary frames** are raw PCM16, little endian, mono, 24 kHz — in both directions. Microphone audio goes up,
model audio comes down. No header, no framing: every frame is a whole number of samples.

**Text frames** are JSON events, sidecar → browser:

| Event | Meaning |
|---|---|
| `{"type":"state","state":"connecting"\|"ready"\|"responding"\|"working"\|"listening"}` | Coarse status for the UI. `response.done` adds `response_status`. |
| `{"type":"speech_started"}` | **Barge-in. The client must stop and flush playback immediately.** |
| `{"type":"speech_stopped"}` | The user stopped speaking; a response is coming. |
| `{"type":"transcript","role":"user"\|"assistant","text":"…","final":false}` | Transcript delta (append). With `final: true`, `text` is the complete utterance and replaces the deltas. |
| `{"type":"tool_call","name":"ask_hermes","status":"started"\|"done"\|"failed"\|"cancelled"}` | Delegate progress. |
| `{"type":"error","message":"…","fatal":true\|false}` | Fatal errors are followed by the socket closing. |

Text frames from the browser are currently ignored (reserved).

Because audio and events share one ordered WebSocket, `speech_started` is guaranteed to arrive after every audio
frame that preceded it and before any that follows — so "stop and flush" is exact.

## Design decisions

### Why a speech-to-speech model, not STT → LLM → TTS

A classic pipeline (speech-to-text, then the LLM, then text-to-speech) would let Hermes be the only model
involved, which is attractive. It was rejected for the voice layer because:

- **Turn-taking and barge-in become your problem.** You need your own VAD, end-of-turn detection, and
  cancellation plumbing across three services. Realtime models do this natively and well.
- **Latency stacks up.** Three sequential network hops, and a Hermes agent turn can take many seconds — during
  which a pipeline is simply silent. A realtime model can acknowledge instantly ("let me check") and keep the
  conversation alive while the agent works.
- **It sounds worse.** Speech-to-speech models keep prosody and handle disfluent, overlapping speech naturally.
- **More parts.** Three providers, three keys, three failure modes.

The cost of the chosen design is that a second (small) model sits in the conversation. That is contained by
making it a thin voice: its instructions send anything substantive through `ask_hermes`, so the Hermes profile
stays the single source of knowledge and action.

### Why a direct protocol implementation instead of pipecat

[`pipecat-ai`](https://github.com/pipecat-ai/pipecat) was evaluated, since its `OpenAIRealtimeLLMService` accepts
a custom `base_url`. The direct implementation was chosen because it has fewer moving parts:

- **Browser transport.** Pipecat's browser story is its client SDKs (npm packages, a bundler) over WebRTC or a
  protobuf-framed WebSocket. This project's client is two static files with no build step.
- **Dependency weight.** `pipecat-ai` 1.19's *core* requirements include `numpy`, `onnxruntime`, `Pillow`,
  `soundfile`, `openai`, `aiohttp`, `protobuf` and more — hundreds of megabytes for an image that only needs to
  relay audio frames. hermes-voice needs `fastapi`, `uvicorn`, `websockets`, `httpx`, `pyyaml`, `pydantic`.
- **Alpha API with per-model quirks.** OpenRouter Realtime is new and its models deviate from the GA schema in
  small ways (see [configuration.md](configuration.md#model-quirks)). Owning a few hundred lines of protocol code makes
  those easy to see, handle and test, instead of working around a framework's assumptions about OpenAI.
- **The job is small.** No local VAD, no audio processing, no pipeline of processors — just a bridge with a tool
  call in the middle.

The protocol module (`sidecar/realtime.py`) is isolated: pure functions for building and parsing events, plus a
thin WebSocket wrapper. If pipecat (or anything else) becomes the better choice later, only that module and
`pipeline.py` change.

### Other choices

- **Server-side keys, browser talks only to the sidecar.** The browser could speak to OpenRouter directly, but
  that would put an API key in the page.
- **Raw PCM over binary WebSocket frames** rather than WebRTC: no signalling, no TURN, works through any reverse
  proxy that supports WebSockets, and the upstream format is PCM16 at 24 kHz anyway — the sidecar never
  transcodes.
- **Non-streaming delegate call.** The voice model needs the complete answer to speak it; streaming would add
  complexity for no audible benefit.
- **Personas that fail validation do not stop the service.** A typo in one file should not take down the others.
- **Same-origin check on the WebSocket.** Without it, any website open in your browser could connect to the
  sidecar on your LAN and drive your agent.
