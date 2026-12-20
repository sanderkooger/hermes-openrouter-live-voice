"""The Wyoming bridge, end to end over loopback with a mocked sidecar."""

from __future__ import annotations

import asyncio
import contextlib
import socket

import httpx
import pytest
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event, async_read_event, async_write_event
from wyoming.info import Describe, Info
from wyoming.tts import Synthesize

from sidecar import wyoming_bridge as wb


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


async def connect(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    last: Exception | None = None
    for _ in range(100):
        try:
            return await asyncio.open_connection("127.0.0.1", port)
        except OSError as exc:  # server still starting
            last = exc
            await asyncio.sleep(0.02)
    raise AssertionError(f"wyoming server did not start: {last}")


async def read_until(writer, reader, event_type: str) -> Event:
    for _ in range(100):
        event = await asyncio.wait_for(async_read_event(reader), timeout=5)
        if event is not None and event.type == event_type:
            return event
    raise AssertionError(f"never saw {event_type}")


def make_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/tts":
            return httpx.Response(200, content=b"\x10\x00" * 5000)  # 10 kB of 16-bit mono PCM
        if request.url.path == "/api/stt":
            return httpx.Response(200, json={"text": "hello from wyoming"})
        raise AssertionError(f"unexpected sidecar call {request.url}")

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_describe_lists_persona_as_asr_and_tts() -> None:
    seen: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=make_transport(seen))
    port = free_port()
    task = asyncio.create_task(
        wb.serve("http://sidecar.test", "assistant", host="127.0.0.1", port=port, client=client)
    )
    try:
        reader, writer = await connect(port)
        await async_write_event(Describe().event(), writer)
        info_event = await read_until(writer, reader, "info")
        info = Info.from_event(info_event)
        assert info.asr and info.asr[0].models[0].name == "assistant"
        assert info.tts and info.tts[0].voices[0].name == "assistant"
        writer.close()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await client.aclose()


@pytest.mark.asyncio
async def test_synthesize_streams_pcm_and_records_text() -> None:
    seen: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=make_transport(seen))
    port = free_port()
    task = asyncio.create_task(
        wb.serve("http://sidecar.test", "assistant", host="127.0.0.1", port=port, client=client)
    )
    try:
        reader, writer = await connect(port)
        await async_write_event(Synthesize(text="Good morning").event(), writer)

        start = AudioStart.from_event(await read_until(writer, reader, "audio-start"))
        assert (start.rate, start.width, start.channels) == (24000, 2, 1)
        got = 0
        while True:
            event = await asyncio.wait_for(async_read_event(reader), timeout=5)
            assert event is not None
            if event.type == "audio-chunk":
                got += len(AudioChunk.from_event(event).audio)
            elif event.type == "audio-stop":
                break
        assert got == 10000  # the whole mocked PCM came through
        tts_call = seen[-1]
        assert tts_call.url.path == "/api/tts"
        assert tts_call.content == b'{"persona":"assistant","text":"Good morning"}'
        writer.close()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await client.aclose()


@pytest.mark.asyncio
async def test_transcribe_before_audio_answers_after_audio_stop() -> None:
    """HA's Wyoming STT sends Transcribe(language=...) first, then the audio stream."""
    seen: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=make_transport(seen))
    port = free_port()
    task = asyncio.create_task(
        wb.serve("http://sidecar.test", "assistant", host="127.0.0.1", port=port, client=client)
    )
    try:
        reader, writer = await connect(port)
        await async_write_event(Transcribe(language="en").event(), writer)
        try:
            early = await asyncio.wait_for(async_read_event(reader), timeout=0.3)
            raise AssertionError(f"bridge answered before audio: {early}")
        except asyncio.TimeoutError:
            pass  # correct: nothing to answer yet
        await async_write_event(AudioStart(rate=16000, width=2, channels=1).event(), writer)
        await async_write_event(
            AudioChunk(rate=16000, width=2, channels=1, audio=b"\x01\x02" * 800).event(), writer
        )
        await async_write_event(AudioStop().event(), writer)

        transcript = Transcript.from_event(await read_until(writer, reader, "transcript"))
        assert transcript.text == "hello from wyoming"
        assert not seen or seen[-1].url.path == "/api/stt"
        writer.close()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await client.aclose()


@pytest.mark.asyncio
async def test_audio_stream_transcribes_to_text() -> None:
    seen: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=make_transport(seen))
    port = free_port()
    task = asyncio.create_task(
        wb.serve("http://sidecar.test", "assistant", host="127.0.0.1", port=port, client=client)
    )
    try:
        reader, writer = await connect(port)
        await async_write_event(AudioStart(rate=16000, width=2, channels=1).event(), writer)
        await async_write_event(
            AudioChunk(rate=16000, width=2, channels=1, audio=b"\x01\x02" * 800).event(), writer
        )
        await async_write_event(AudioStop().event(), writer)
        await async_write_event(Transcribe().event(), writer)

        transcript = Transcript.from_event(await read_until(writer, reader, "transcript"))
        assert transcript.text == "hello from wyoming"
        stt_call = seen[-1]
        assert stt_call.url.path == "/api/stt"
        assert stt_call.url.params["persona"] == "assistant"
        assert stt_call.content[:4] == b"RIFF"  # a real WAV was built from the chunks
        writer.close()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await client.aclose()
