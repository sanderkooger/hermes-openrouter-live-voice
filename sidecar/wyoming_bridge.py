"""Wyoming bridge: serve a persona's STT and TTS over the Wyoming protocol.

Home Assistant's Wyoming integration connects to this TCP server and exposes it as
speech-to-text and text-to-speech entities for turn-based Assist pipelines. Every
request is forwarded to the sidecar's own HTTP helpers (``POST /api/tts`` and
``POST /api/stt``) so the persona's voice, models and OpenRouter key stay in one
place.

Usage (one process per persona):

    python -m sidecar.wyoming_bridge --persona assistant --port 10310 \
        --sidecar-url http://127.0.0.1:8787
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import wave

import httpx
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import Synthesize

from . import APP_NAME, __version__

log = logging.getLogger("hermes_live_voice.wyoming")

PROJECT_URL = "https://github.com/sanderkooger/hermes-openrouter-live-voice"
AUDIO_CHUNK_BYTES = 4096
TTS_RATE = 24000  # what the sidecar's /api/tts returns: 16-bit mono PCM at 24 kHz


def build_info(persona: str, voice: str | None = None,
               languages: list[str] | None = None) -> Info:
    """What HA discovers when it connects: one ASR model and one TTS voice (the persona)."""
    attribution = Attribution(name=APP_NAME, url=PROJECT_URL)
    # The Qwen voice/ASR family covers these; Dutch and Ukrainian work in practice
    # too even though Qwen's official list leaves them out.
    langs = languages or [
        "en", "nl", "fr", "de", "es", "it", "pt", "ru", "uk", "ar",
        "zh", "ja", "ko", "th", "vi", "id",
    ]
    return Info(
        asr=[
            AsrProgram(
                name=APP_NAME,
                attribution=attribution,
                installed=True,
                description="OpenRouter speech-to-text for a Hermes persona",
                version=__version__,
                models=[
                    AsrModel(
                        name=persona,
                        attribution=attribution,
                        installed=True,
                        description=f"Hermes persona {persona} (OpenRouter transcription)",
                        version=__version__,
                        languages=langs,
                    )
                ],
            )
        ],
        tts=[
            TtsProgram(
                name=APP_NAME,
                attribution=attribution,
                installed=True,
                description="OpenRouter text-to-speech for a Hermes persona",
                version=__version__,
                voices=[
                    TtsVoice(
                        name=persona,
                        attribution=attribution,
                        installed=True,
                        description=voice or f"Hermes persona {persona}",
                        version=__version__,
                        languages=langs,
                    )
                ],
            )
        ],
    )


class BridgeHandler(AsyncEventHandler):
    """One Wyoming connection: forwards TTS/STT to the sidecar's HTTP API."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *,
                 info: Info, client: httpx.AsyncClient, sidecar_url: str, persona: str) -> None:
        super().__init__(reader, writer)
        self._info = info
        self._client = client
        self._sidecar_url = sidecar_url.rstrip("/")
        self._persona = persona
        self._rate = 16000
        self._width = 2
        self._channels = 1
        self._chunks: list[bytes] = []
        # HA's Wyoming STT sends Transcribe(language=...) *before* AudioStart and
        # waits for the Transcript after AudioStop. Other clients send Transcribe
        # after AudioStop. Only answer once both have arrived.
        self._transcribe_requested = False
        self._audio_stopped = False

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self._info.event())
            return True
        if Synthesize.is_type(event.type):
            synthesize = Synthesize.from_event(event)
            await self._synthesize(synthesize.text)
            return True
        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            self._rate, self._width, self._channels = start.rate, start.width, start.channels
            self._chunks = []
            self._audio_stopped = False
            return True
        if AudioChunk.is_type(event.type):
            self._chunks.append(AudioChunk.from_event(event).audio)
            return True
        if AudioStop.is_type(event.type):
            self._audio_stopped = True
            if self._transcribe_requested:
                await self._transcribe()
            return True
        if Transcribe.is_type(event.type):
            self._transcribe_requested = True
            if self._audio_stopped:
                await self._transcribe()
            return True
        log.debug("ignoring wyoming event %s", event.type)
        return True

    async def _synthesize(self, text: str) -> None:
        try:
            response = await self._client.post(
                f"{self._sidecar_url}/api/tts",
                json={"persona": self._persona, "text": text},
                timeout=60.0,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("tts for %s failed: %s", self._persona, type(exc).__name__)
            await self.write_event(AudioStop().event())
            return
        pcm = response.content
        await self.write_event(AudioStart(rate=TTS_RATE, width=2, channels=1).event())
        for offset in range(0, len(pcm), AUDIO_CHUNK_BYTES):
            chunk = pcm[offset:offset + AUDIO_CHUNK_BYTES]
            await self.write_event(
                AudioChunk(rate=TTS_RATE, width=2, channels=1, audio=chunk).event()
            )
        await self.write_event(AudioStop().event())

    async def _transcribe(self) -> None:
        frames = b"".join(self._chunks)
        self._chunks = []
        if not frames:
            await self.write_event(Transcript(text="").event())
            return
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(self._channels)
            wav.setsampwidth(self._width)
            wav.setframerate(self._rate)
            wav.writeframes(frames)
        try:
            response = await self._client.post(
                f"{self._sidecar_url}/api/stt",
                params={"persona": self._persona},
                content=buf.getvalue(),
                headers={"Content-Type": "audio/wav"},
                timeout=60.0,
            )
            response.raise_for_status()
            text = str(response.json().get("text", ""))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("stt for %s failed: %s", self._persona, type(exc).__name__)
            text = ""
        self._transcribe_requested = False
        self._audio_stopped = False
        await self.write_event(Transcript(text=text).event())


async def serve(sidecar_url: str, persona: str, host: str = "0.0.0.0", port: int = 10310, *,
                voice: str | None = None, languages: list[str] | None = None,
                client: httpx.AsyncClient | None = None) -> None:
    info = build_info(persona, voice, languages)
    server = AsyncServer.from_uri(f"tcp://{host}:{port}")
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient()
    try:
        def factory(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> BridgeHandler:
            return BridgeHandler(reader, writer, info=info, client=client,  # type: ignore[arg-type]
                                 sidecar_url=sidecar_url, persona=persona)

        log.info("wyoming bridge for persona %s on %s:%d", persona, host, port)
        await server.run(factory)
    finally:
        if owns_client:
            await client.aclose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Wyoming STT/TTS bridge for a Hermes live-voice persona")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=10310)
    parser.add_argument("--sidecar-url", default="http://127.0.0.1:8787")
    parser.add_argument("--persona", required=True)
    parser.add_argument("--voice", default=None, help="voice description shown in Home Assistant")
    parser.add_argument("--languages", default="en", help="comma separated language codes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    langs = [code.strip() for code in args.languages.split(",") if code.strip()]
    asyncio.run(serve(args.sidecar_url, args.persona, args.host, args.port,
                      voice=args.voice, languages=langs))


if __name__ == "__main__":
    main()
