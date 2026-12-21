# Home Assistant: turn-based voice (Wyoming STT/TTS)

Use the same persona voice inside a Home Assistant **Assist pipeline**: Home Assistant
sends your speech to the sidecar's speech-to-text, your conversation agent (for example
a Hermes-backed agent) produces the reply, and the sidecar speaks it with the persona's
voice. Meanwhile the live conversation page (and `/ws`) gives you the realtime,
interruptible conversation for the same persona.

```
satellite / phone ── wav ──▶ HA Assist ─ stt.* ──▶ wyoming bridge ── ▶ sidecar POST /api/stt
                                                    (TCP :10310)       │  Qwen ASR via OpenRouter
                                ◀─ wav ── HA ◀─ tts.* ◀────────────────┘
HA conversation agent (Hermes profile) ── text ──▶ reply
```

## 1. The HTTP helpers

Two endpoints on the sidecar make this work; both use the persona's own key and
settings, so no second service holds a secret:

| Endpoint | Body | Returns |
|---|---|---|
| `POST /api/tts` | `{"persona": "assistant", "text": "..."}` (optional `voice`) | raw 24 kHz 16-bit mono PCM |
| `POST /api/stt?persona=assistant` | a WAV file as the request body | `{"text": "..."}` |

Defaults per persona, override with `tts_model:` / `tts_voice:` / `stt_model:` in the persona YAML:

- `tts_model: qwen/qwen-audio-3.1-tts-flash` — voices are Qwen v3.1 names (`Emily_v3.1`, `Eric_v3.1`, `David_v3.1`, …); the persona's own `voice` is used.
- `tts_voice:` — voice for `/api/tts` when the TTS model's names differ from the live model's. For example a Gemini TTS model: `tts_model: google/gemini-3.8-flash-tts` with `tts_voice: en-gb-commercial-1` (Winchester English) or `Zephyr` (the extended voice library gives regional accents straight away).
- `stt_model: qwen/qwen-audio-3.1-asr-flash` — multilingual ASR, language is auto-detected. Swap it for another OpenRouter transcription model if you prefer, e.g. `google/gemini-3.5-transcribe`.

## 2. Run the Wyoming bridge

Home Assistant cannot call HTTP TTS/STT itself; the **Wyoming** protocol is how it
talks to speech services (the same protocol as `wyoming-piper` and `wyoming-whisper`).
The bridge speaks Wyoming in front of the two endpoints.

With Docker Compose the repository's `docker-compose.yml` already contains a second
service (`hermes-openrouter-live-voice-wyoming`) that runs the bridge for the example
persona on port 10310, publishes that port itself and reaches the sidecar at
`http://hermes-openrouter-live-voice:8787`. Keep the bridge in its own network
namespace (as the repo's compose file does) rather than `network_mode: service:…`:
a shared namespace is stranded every time the sidecar container is recreated.
Change `--persona` or the port there, or run it yourself:

```bash
python -m sidecar.wyoming_bridge --persona assistant --port 10310 \
    --sidecar-url http://127.0.0.1:8787
```

- One bridge process per persona, each on its own port (10310, 10311, …).
- 10310 because `wyoming-whisper` commonly holds 10300.
- Publish the Wyoming port on the Home Assistant host's network, e.g. `- "10310:10310"` in compose, or use `127.0.0.1:10310:10310` behind a reverse proxy / tunnel.
- The sidecar HTTP port itself does not need to be reachable from Home Assistant; only the bridge port does.

## 3. Add it in Home Assistant

1. **Settings → Devices & services → Add integration → Wyoming**, host = the machine
   running the sidecar, port = the bridge port (10310).
2. The integration discovers one ASR model and one TTS voice (the persona name) and
   creates entities `stt.<program>` and `tts.<program>`.
3. In your Assist pipeline (**Settings → Voice assistants**):
   - **Speech-to-text**: the new `stt.*` entity, language as you like.
   - **Text-to-speech**: the new `tts.*` entity, voice = the persona name.
   - **Conversation agent**: your Hermes-backed agent (for example the
     Extended OpenAI Conversation integration pointed at
     `http://<sidecar-host>:8642/p/<profile>/v1`, see `docs/hermes-setup.md`), or any
     other agent you use.
   - Leave **Prefer local intents** on to keep built-in commands ("what time is it")
     fast and offline.
4. Attach the pipeline to a satellite / wake word, or use it from the phone app.

## 4. Notes

- **Language**: recognition is auto-detected by the ASR model regardless of the
  pipeline language, so Dutch, French, Ukrainian, etc. work without per-language setup.
  The bridge advertises the Qwen language set (en, nl, fr, de, es, it, pt, ru, uk, ar,
  zh, ja, ko, th, vi, id).
- **Order of events**: Home Assistant's Wyoming STT sends `transcribe` before the
  audio (it carries the language) and expects the `transcript` after `audio-stop`; the
  bridge handles that, and also the older order used by other clients.
- **Security**: the sidecar endpoints have no authentication (the server is meant for
  a trusted LAN / behind a tunnel). The Wyoming bridge has none either — bind its port
  where only Home Assistant can reach it.
- **Testing phrases** (with a Hermes conversation agent behind the pipeline):
  - local fast intents: "what time is it", "turn on the living room lights", "dim the living room to 50 percent"
  - through the agent: "are the living room lights on?", "is the bedroom window open?" — and any Dutch/French sentence.
- **Costs**: TTS is billed per output audio token by OpenRouter, STT per audio second. Ten short voice commands a day costs cents.

## 5. Troubleshooting

- `stt.*` entity exists but every pipeline run ends straight after the wake word with
  `empty transcript`: check the bridge log (`docker compose logs`); an empty body or an
  upstream 4xx/5xx will show up as `stt failed` there and in the sidecar log.
- Wyoming integration says "Failed to connect": the bridge is not listening on the
  address/port, or a firewall blocks it. `python - <<'EOF'` with `socket.create_connection(("host", 10310))` is a quick test.
- Port clash on start: another speech service already holds that port (10300 is often
  taken by wyoming-whisper). Pick another, and update the Wyoming integration port.
- Voice is wrong: the TTS voice comes from the persona YAML `voice:` (or the default
  model's voice) — update the persona and restart the sidecar.
