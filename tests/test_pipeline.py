"""VoiceSession end-to-end with in-memory fakes: bridging, delegate tool, barge-in."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

from sidecar import delegate as d
from sidecar.pipeline import CANCELLED_OUTPUT, VoiceSession

from .fakes import B64, PCM, FakeBrowser, FakeDelegate, FakeUpstream, settle, wait_for


@asynccontextmanager
async def running(delegate: FakeDelegate | None = None, model: str = "fish-audio/realtime-1-mini"):
    up, browser = FakeUpstream(), FakeBrowser()
    delegate = delegate or FakeDelegate()
    session = VoiceSession(upstream=up, browser=browser, delegate=delegate, model=model,
                           instructions="Be brief.", voice="reese")
    task = asyncio.create_task(session.run())
    await settle()
    try:
        yield session, up, browser, delegate
    finally:
        browser.feed(None)
        await asyncio.wait_for(task, 2)


def call(call_id: str = "c1", task: str = "what is the weather", rid: str = "r1") -> dict:
    return {"type": "response.function_call_arguments.done", "call_id": call_id, "name": "ask_hermes",
            "arguments": json.dumps({"task": task}), "response_id": rid}


def outputs(up: FakeUpstream) -> list[dict]:
    return [e["item"] for e in up.sent if e["type"] == "conversation.item.create"]


async def test_session_update_is_first_and_declares_tool() -> None:
    async with running() as (_, up, _browser, _delegate):
        first = up.sent[0]
        assert first["type"] == "session.update"
        assert first["session"]["tools"][0]["name"] == "ask_hermes"
        assert first["session"]["audio"]["output"]["voice"] == "reese"


async def test_toolless_model_gets_no_tools() -> None:
    async with running(model="google/gemini-live-1") as (_, up, _browser, _delegate):
        assert "tools" not in up.sent[0]["session"]


async def test_audio_is_bridged_both_ways() -> None:
    async with running() as (_, up, browser, _delegate):
        browser.feed(PCM)
        browser.feed(b"\x01\x02\x03")  # odd length: trailing byte dropped
        browser.feed(b"")
        browser.feed('{"type":"ping"}')
        await wait_for(lambda: up.types().count("input_audio_buffer.append") == 2)
        assert up.sent[1] == {"type": "input_audio_buffer.append", "audio": B64}

        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed({"type": "response.audio.delta", "delta": B64, "response_id": "r1"})
        up.feed({"type": "response.output_audio.delta", "delta": B64, "response_id": "r1"})
        up.feed({"type": "response.audio_transcript.delta", "delta": "Hello", "response_id": "r1"})
        await wait_for(lambda: len(browser.audio) == 2)
        await settle()
        assert browser.audio == [PCM, PCM]
        assert {"type": "transcript", "role": "assistant", "text": "Hello", "final": False} in browser.events


async def test_delegate_result_is_returned_then_response_requested() -> None:
    async with running(FakeDelegate("It is sunny.")) as (_, up, browser, delegate):
        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed(call())
        up.feed({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
        await wait_for(lambda: "response.create" in up.types())
        assert delegate.tasks == ["what is the weather"]
        assert outputs(up) == [{"type": "function_call_output", "call_id": "c1", "output": "It is sunny."}]
        types = up.types()
        assert types.index("conversation.item.create") < types.index("response.create")
        await settle()
        assert [e["status"] for e in browser.of_type("tool_call")] == ["started", "done"]


async def test_response_create_waits_for_the_calling_response_to_finish() -> None:
    async with running(FakeDelegate("fast")) as (_, up, _browser, _delegate):
        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed(call())
        await wait_for(lambda: len(outputs(up)) == 1)
        await settle()
        assert "response.create" not in up.types()  # r1 still active
        up.feed({"type": "response.done", "response": {"id": "r1"}})
        await wait_for(lambda: "response.create" in up.types())


async def test_duplicate_function_call_reports_run_once() -> None:
    async with running() as (_, up, _browser, delegate):
        up.feed(call())
        up.feed({"type": "response.output_item.done", "response_id": "r1",
                 "item": {"type": "function_call", "call_id": "c1", "name": "ask_hermes",
                          "arguments": '{"task":"what is the weather"}'}})
        await wait_for(lambda: "response.create" in up.types())
        await settle()
        assert len(delegate.tasks) == 1 and len(outputs(up)) == 1


async def test_function_name_taken_from_output_item_added() -> None:
    async with running() as (_, up, _browser, delegate):
        up.feed({"type": "response.output_item.added",
                 "item": {"type": "function_call", "call_id": "c1", "name": "ask_hermes"}})
        nameless = call()
        del nameless["name"]
        up.feed(nameless)
        await wait_for(lambda: len(delegate.tasks) == 1)


async def test_delegate_failure_is_spoken_and_session_stays_usable() -> None:
    async with running(FakeDelegate(d.MSG_UNREACHABLE, ok=False)) as (_, up, browser, delegate):
        up.feed(call("c1"))
        await wait_for(lambda: up.types().count("response.create") == 1)
        assert outputs(up)[0]["output"] == d.MSG_UNREACHABLE
        await settle()
        assert browser.of_type("tool_call")[-1]["status"] == "failed"
        # still alive: audio flows and a second call works
        browser.feed(PCM)
        up.feed(call("c2", "try again"))
        await wait_for(lambda: up.types().count("response.create") == 2)
        assert delegate.tasks == ["what is the weather", "try again"]
        assert "input_audio_buffer.append" in up.types()


async def test_delegate_exception_does_not_kill_session() -> None:
    class Boom(FakeDelegate):
        async def ask(self, task: str):
            raise RuntimeError("bug")

    async with running(Boom()) as (_, up, _browser, _delegate):
        up.feed(call())
        await wait_for(lambda: "response.create" in up.types())
        assert "couldn't reach the agent" in outputs(up)[0]["output"]


async def test_barge_in_stops_playback_cancels_response_and_drops_late_audio() -> None:
    async with running() as (_, up, browser, _delegate):
        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed({"type": "response.audio.delta", "delta": B64, "response_id": "r1"})
        up.feed({"type": "input_audio_buffer.speech_started"})
        up.feed({"type": "response.audio.delta", "delta": B64, "response_id": "r1"})  # late
        up.feed({"type": "response.audio_transcript.delta", "delta": "late", "response_id": "r1"})
        up.feed({"type": "response.audio.delta", "delta": B64})  # late, no id
        await wait_for(lambda: "output_audio_buffer.clear" in up.types())
        await settle()

        assert len(browser.audio) == 1
        assert not any(e.get("text") == "late" for e in browser.events)
        types = up.types()
        assert types.index("response.cancel") < types.index("output_audio_buffer.clear")
        # the browser is told to stop before anything is sent upstream
        assert browser.of_type("speech_started") == [{"type": "speech_started"}]

        # mic audio still flows, and the next response is audible
        browser.feed(PCM)
        up.feed({"type": "response.done", "response": {"id": "r1", "status": "cancelled"}})
        up.feed({"type": "response.created", "response": {"id": "r2"}})
        up.feed({"type": "response.audio.delta", "delta": B64, "response_id": "r2"})
        await wait_for(lambda: len(browser.audio) == 2)
        assert "input_audio_buffer.append" in up.types()


async def test_barge_in_while_idle_only_stops_browser_playback() -> None:
    async with running() as (_, up, browser, _delegate):
        up.feed({"type": "input_audio_buffer.speech_started"})
        await wait_for(lambda: browser.of_type("speech_started"))
        await settle()
        assert "response.cancel" not in up.types() and "output_audio_buffer.clear" not in up.types()


async def test_gemini_live_gets_no_response_cancel() -> None:
    async with running(model="google/gemini-live-1") as (_, up, browser, _delegate):
        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed({"type": "input_audio_buffer.speech_started"})
        await wait_for(lambda: "output_audio_buffer.clear" in up.types())
        assert "response.cancel" not in up.types()
        assert browser.of_type("speech_started")


async def test_barge_in_cancels_in_flight_delegate() -> None:
    async with running(FakeDelegate(delay=30)) as (_, up, browser, delegate):
        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed(call())
        up.feed({"type": "response.done", "response": {"id": "r1"}})
        await asyncio.wait_for(delegate.started.wait(), 1)
        up.feed({"type": "input_audio_buffer.speech_started"})
        await wait_for(lambda: delegate.cancelled == 1)
        await settle()
        # the dangling function call is settled, but no response is forced
        assert outputs(up) == [{"type": "function_call_output", "call_id": "c1", "output": CANCELLED_OUTPUT}]
        assert "response.create" not in up.types()
        assert [e["status"] for e in browser.of_type("tool_call")] == ["started", "cancelled"]

        # a later call works normally
        delegate.delay = 0
        up.feed(call("c2", "second"))
        await wait_for(lambda: "response.create" in up.types())
        assert outputs(up)[-1]["call_id"] == "c2" and outputs(up)[-1]["output"] == "It is sunny."


async def test_cancel_errors_from_upstream_are_not_fatal_or_shown() -> None:
    async with running() as (_, up, browser, _delegate):
        up.feed({"type": "response.created", "response": {"id": "r1"}})
        up.feed({"type": "input_audio_buffer.speech_started"})
        await wait_for(lambda: "response.cancel" in up.types())
        cancel = next(e for e in up.sent if e["type"] == "response.cancel")
        up.feed({"type": "error", "error": {"message": "unsupported event", "event_id": cancel["event_id"]}})
        up.feed({"type": "error", "error": {"code": "response_cancel_not_active", "message": "nope"}})
        up.feed({"type": "error", "error": {"message": "output_audio_buffer.clear is not supported"}})
        up.feed({"type": "error", "error": {"message": "something real broke"}})
        await wait_for(lambda: browser.of_type("error"))
        await settle()
        assert browser.of_type("error") == [
            {"type": "error", "message": "something real broke", "fatal": False}]
        browser.feed(PCM)  # still usable
        await wait_for(lambda: "input_audio_buffer.append" in up.types())


async def test_browser_close_closes_upstream_and_cancels_delegate() -> None:
    up, browser, delegate = FakeUpstream(), FakeBrowser(), FakeDelegate(delay=30)
    session = VoiceSession(upstream=up, browser=browser, delegate=delegate,
                           model="fish-audio/realtime-1-mini", instructions="x", voice=None)
    task = asyncio.create_task(session.run())
    await settle()
    up.feed(call())
    await asyncio.wait_for(delegate.started.wait(), 1)
    browser.feed(None)  # browser WebSocket closed
    await asyncio.wait_for(task, 1)
    assert up.closed and delegate.cancelled == 1
    assert session.close_reason == "client_closed"


async def test_upstream_close_ends_session() -> None:
    up, browser = FakeUpstream(), FakeBrowser()
    session = VoiceSession(upstream=up, browser=browser, delegate=FakeDelegate(),
                           model="fish-audio/realtime-1-mini", instructions="x", voice=None)
    task = asyncio.create_task(session.run())
    await settle()
    up.end()
    await asyncio.wait_for(task, 1)
    assert up.closed and session.close_reason == "upstream_closed"


async def test_oversized_frames_are_not_forwarded() -> None:
    async with running() as (_, up, browser, _delegate):
        browser.feed(b"\x00" * (300 * 1024))
        browser.feed(PCM)
        await wait_for(lambda: "input_audio_buffer.append" in up.types())
        await settle()
        assert up.types().count("input_audio_buffer.append") == 1
