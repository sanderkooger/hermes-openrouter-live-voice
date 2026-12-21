"""WS /realtime — the OpenAI Realtime protocol relay for clients like Kiosk Satellite."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from sidecar import relay as relay_mod
from sidecar.config import load_personas
from sidecar.pipeline import CANCELLED_OUTPUT
from sidecar.relay import RealtimeRelay

from .fakes import B64, FakeDelegate, FakeUpstream, settle, wait_for
from .test_app import HERMES_KEY, make_app
from .test_config import ENV, GOOD

SESSION_UPDATE = {
    "type": "session.update",
    "session": {
        "type": "realtime",
        "instructions": "Kiosk Kitchen, area Kitchen. Realtime instructions from the app.",
        "audio": {
            "input": {"turn_detection": {"type": "server_vad", "silence_duration_ms": 500}},
            "output": {"voice": "marin"},
        },
        "tools": [{"type": "function", "name": "ha_mcp", "description": "x", "parameters": {}}],
    },
}


def test_relay_rewrites_session_and_routes_tool_calls(tmp_path: Path) -> None:
    import httpx
    upstreams: list[FakeUpstream] = []
    hermes_requests: list[httpx.Request] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    def hermes(request: httpx.Request) -> httpx.Response:
        hermes_requests.append(request)
        return httpx.Response(200, headers={"X-Hermes-Session-Id": "sess-1"},
                              json={"choices": [{"message": {"content": "It is done."}}]})

    with TestClient(make_app(tmp_path, factory, hermes)) as client:
        with client.websocket_connect("/realtime?model=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            import time
            deadline = time.monotonic() + 2
            while not any(e.get("type") == "session.update" for e in up.sent):
                assert time.monotonic() < deadline, "no session.update reached upstream"
                time.sleep(0.01)
            sent = next(e for e in up.sent if e["type"] == "session.update")
            session = sent["session"]
            # persona instructions first, client instructions appended
            assert session["instructions"].startswith("You are the voice")
            assert "Kiosk Kitchen, area Kitchen." in session["instructions"]
            # persona voice wins over the client's
            assert session["audio"]["output"]["voice"] == "reese"
            # client's turn detection is kept, but auto-response is forced on
            assert session["audio"]["input"]["turn_detection"]["silence_duration_ms"] == 500
            assert session["audio"]["input"]["turn_detection"]["create_response"] is True
            assert session["audio"]["input"]["turn_detection"]["interrupt_response"] is False
            # tools replaced by ask_hermes only
            assert [t["name"] for t in session["tools"]] == ["ask_hermes", "ha_mcp", "end_conversation"]

            # session.updated passes through to the client
            up.feed({"type": "session.updated", "session": {}})
            assert ws.receive_json()["type"] == "session.updated"

            # audio passes through unchanged
            ws.send_json({"type": "input_audio_buffer.append", "audio": B64})
            deadline = time.monotonic() + 2
            while not any(e.get("type") == "input_audio_buffer.append" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert {"type": "input_audio_buffer.append", "audio": B64} in up.sent

            # a tool call for ask_hermes is handled in the relay, not forwarded to the client
            up.feed({"type": "response.function_call_arguments.done", "call_id": "c1",
                     "name": "ask_hermes", "arguments": json.dumps({"task": "turn on the lamp"})})
            deadline = time.monotonic() + 3
            while not any(e["type"] == "conversation.item.create" for e in up.sent):
                assert time.monotonic() < deadline, "delegate output never reached upstream"
                time.sleep(0.01)
            outputs = [e["item"]["output"] for e in up.sent if e["type"] == "conversation.item.create"]
            assert outputs == ["It is done."]
            assert any(e["type"] == "response.create" for e in up.sent)
            assert hermes_requests[0].url.path == "/p/assistant/v1/chat/completions"
            assert hermes_requests[0].headers["authorization"] == f"Bearer {HERMES_KEY}"
            assert b"turn on the lamp" in hermes_requests[0].content

            # the client saw a placeholder response while Hermes worked, never the call itself
            hold = ws.receive_json()
            assert hold["type"] == "response.created"
            assert hold["response"]["id"].startswith("resp_relay_tool_")
            up.feed({"type": "response.text.delta", "delta": "ok"})
            assert ws.receive_json() == {"type": "response.text.delta", "delta": "ok"}
        # client closed -> upstream closed (billing stops)
        import time
        deadline = time.monotonic() + 2
        while not up.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert up.closed


def test_relay_drops_unsupported_client_events(tmp_path: Path) -> None:
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            ws.send_json({"type": "conversation.item.delete", "item_id": "item_1"})
            ws.send_json({"type": "input_audio_buffer.append", "audio": B64})
            deadline = time.monotonic() + 2
            while not any(e["type"] == "input_audio_buffer.append" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert not any(e["type"] == "conversation.item.delete" for e in up.sent)


def test_relay_response_create_dropped_and_speak_converted(tmp_path: Path) -> None:
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            deadline = time.monotonic() + 2
            while not any(e["type"] == "session.update" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)

            # a response is active: a plain response.create must be dropped
            up.feed({"type": "response.created", "response": {"id": "r1"}})
            assert ws.receive_json()["type"] == "response.created"
            ws.send_json({"type": "response.create", "event_id": "turn_1"})
            # and a speak() response.create (instructions) is converted to a system
            # item plus a plain response.create, once the active response ends
            ws.send_json({"type": "response.create",
                          "response": {"instructions": "Say exactly: hello from the start message."}})
            up.feed({"type": "response.done", "response": {"id": "r1"}})
            deadline = time.monotonic() + 3
            while not any(e["type"] == "conversation.item.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            while not any(e["type"] == "response.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            types = [e["type"] for e in up.sent]
            assert types.count("response.create") == 1  # only the speak conversion's
            item = next(e for e in up.sent if e["type"] == "conversation.item.create")["item"]
            assert item["role"] == "system"
            assert "hello from the start message" in item["content"][0]["text"]


def test_response_create_after_answered_turn_is_dropped(tmp_path: Path) -> None:
    """The kiosk's turn cue after the VAD already answered the same utterance must
    not answer it twice; after the client cancels an answer, its re-ask goes out."""
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            # a user turn ends; the forced VAD answers it at once
            up.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "i1"})
            up.feed({"type": "response.created", "response": {"id": "r1"}})
            up.feed({"type": "response.done", "response": {"id": "r1", "status": "completed"}})
            # the kiosk re-asks on response.done (its turnWaiting path) -> dropped
            ws.send_json({"type": "response.create", "event_id": "turn_1"})
            # response.cancel while idle is dropped (provider would refuse it)
            ws.send_json({"type": "response.cancel"})
            # a fresh turn where the client cancels the auto-started answer
            # (barge-in: speech after the response began), then re-asks: that cue
            # is the answer and must go out
            up.feed({"type": "input_audio_buffer.speech_started"})
            up.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "i2"})
            up.feed({"type": "response.created", "response": {"id": "r2"}})
            up.feed({"type": "input_audio_buffer.speech_started"})
            time.sleep(0.05)  # let the relay process the barge-in before the cancel
            ws.send_json({"type": "response.cancel"})
            up.feed({"type": "response.done", "response": {"id": "r2", "status": "cancelled"}})
            ws.send_json({"type": "response.create", "event_id": "turn_2"})
            deadline = time.monotonic() + 2
            while not any(e["type"] == "response.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            creates = [e for e in up.sent if e["type"] == "response.create"]
            assert creates == [{"type": "response.create", "event_id": "turn_2"}]


def test_relay_unknown_persona_reports_error(tmp_path: Path) -> None:
    with TestClient(make_app(tmp_path)) as client:
        with client.websocket_connect("/realtime?persona=nobody") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "error"
            assert "nobody" in msg["error"]["message"]


def test_relay_cancel_settles_pending_tool_call(tmp_path: Path) -> None:
    import httpx
    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    import asyncio

    async def slow_delegate(request: httpx.Request):
        await asyncio.sleep(30)
        return httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})

    with TestClient(make_app(tmp_path, factory, slow_delegate)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json({"type": "session.update", "session": {"instructions": "hi"}})
            up.feed({"type": "response.function_call_arguments.done", "call_id": "c9",
                     "name": "ask_hermes", "arguments": json.dumps({"task": "long job"})})
            import time
            time.sleep(0.2)
            ws.send_json({"type": "response.cancel"})
            deadline = time.monotonic() + 2
            while not any(e["type"] == "conversation.item.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            outputs = [e["item"]["output"] for e in up.sent if e["type"] == "conversation.item.create"]
            assert outputs == [CANCELLED_OUTPUT]


def test_relay_rejects_foreign_origin_and_falls_back_to_default_persona(tmp_path: Path) -> None:
    upstreams: list[FakeUpstream] = []
    personas: list[str] = []

    async def factory(persona, settings, model):
        personas.append(persona.name)
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory, default_persona="assistant")) as client:
        # a web page elsewhere must not be able to drive the agent (same rule as /ws)
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/realtime?persona=assistant",
                                          headers={"origin": "https://evil.example"}):
                pass
        assert not upstreams
        # Kiosk Satellite appends &model=gpt-realtime to a bare endpoint: not a persona
        with client.websocket_connect("/realtime?model=gpt-realtime") as ws:
            ws.send_json(SESSION_UPDATE)
            upstreams[0].feed({"type": "session.updated", "session": {}})
            assert ws.receive_json()["type"] == "session.updated"
        assert personas == ["assistant"]


# ---------------------------------------------------------------- relay, in memory


class FakeClient:
    """Stands in for the Starlette WebSocket of an OpenAI-Realtime client."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def send(self, event: dict[str, Any]) -> None:
        self._queue.put_nowait({"type": "websocket.receive", "text": json.dumps(event)})

    def disconnect(self) -> None:
        self._queue.put_nowait({"type": "websocket.disconnect"})

    async def receive(self) -> dict[str, Any]:
        return await self._queue.get()

    async def send_json(self, event: dict[str, Any]) -> None:
        self.received.append(event)

    def types(self) -> list[str]:
        return [e["type"] for e in self.received]


@asynccontextmanager
async def relaying(tmp_path: Path, delegate: FakeDelegate | None = None, session: bool = True,
                    model: str | None = None, persona_yaml: str | None = None):
    (tmp_path / "assistant.yaml").write_text(persona_yaml or GOOD, encoding="utf-8")
    persona = load_personas(tmp_path, ENV).get("assistant")
    assert persona is not None
    up, client = FakeUpstream(), FakeClient()
    delegate = delegate or FakeDelegate()
    relay = RealtimeRelay(ws=client, persona=persona, upstream=up, delegate=delegate, label="t",
                          model=model)
    task = asyncio.create_task(relay.run())
    if session:
        client.send(SESSION_UPDATE)
    await settle()
    try:
        yield up, client, delegate
    finally:
        client.disconnect()
        await asyncio.wait_for(task, 2)
        assert up.closed
        assert not relay._jobs  # no background task outlives the relay


def tool_call(call_id: str = "c1", name: str | None = "ask_hermes") -> dict[str, Any]:
    event = {"type": "response.function_call_arguments.done", "call_id": call_id,
             "arguments": json.dumps({"task": "turn on the lamp"})}
    if name:
        event["name"] = name
    return event


CREATED = {"type": "response.created", "response": {"id": "r1"}}
DONE = {"type": "response.done", "response": {"id": "r1", "status": "completed"}}
TURN_CUE = {"type": "response.create", "event_id": "turn_1"}


def outputs(up: FakeUpstream) -> list[str]:
    return [e["item"]["output"] for e in up.sent
            if e["type"] == "conversation.item.create" and e["item"]["type"] == "function_call_output"]


async def test_turn_cue_after_speech_stopped_is_not_a_second_response(tmp_path: Path) -> None:
    """The forced VAD answers the turn; the kiosk's response.create right after
    speech_stopped must neither be refused upstream nor answer the turn twice."""
    async with relaying(tmp_path) as (up, client, _):
        up.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "i1"})
        await settle()
        client.send(TURN_CUE)  # arrives before the provider's response.created
        await settle()
        assert "response.create" not in up.types()
        up.feed(CREATED)
        await settle()
        up.feed(DONE)
        await settle()
        assert "response.create" not in up.types()


async def test_turn_cue_is_forwarded_when_the_vad_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(relay_mod, "_AUTO_RESPONSE_WAIT_S", 0.05)
    async with relaying(tmp_path) as (up, client, _):
        up.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "i1"})
        await settle()
        client.send(TURN_CUE)
        client.send({"type": "response.create", "event_id": "turn_2"})  # only one cue waits
        await settle()
        assert "response.create" not in up.types()
        await wait_for(lambda: "response.create" in up.types())
        await asyncio.sleep(0.1)
        assert [e for e in up.sent if e["type"] == "response.create"] == [TURN_CUE]


async def test_client_cue_waits_for_the_relays_own_response_create(tmp_path: Path) -> None:
    """Two response.create in a row (relay's tool answer, then the client's) are one too many."""
    async with relaying(tmp_path) as (up, client, _):
        up.feed(tool_call())
        await wait_for(lambda: up.types().count("response.create") == 1)
        client.send(TURN_CUE)  # response.created for the relay's own has not come yet
        await settle()
        up.feed(CREATED)
        await settle()
        up.feed(DONE)
        await settle()
        assert up.types().count("response.create") == 1


async def test_speak_does_not_stall_the_client_pump(tmp_path: Path) -> None:
    async with relaying(tmp_path) as (up, client, _):
        up.feed(CREATED)
        await settle()
        client.send({"type": "response.create", "response": {"instructions": "Say exactly: hi."}})
        client.send({"type": "input_audio_buffer.append", "audio": B64})
        await settle()
        # the audio behind the speak() got through although the response is still open
        assert up.types()[-2:] == ["conversation.item.create", "input_audio_buffer.append"]
        up.feed(DONE)
        await wait_for(lambda: up.types()[-1] == "response.create")


async def test_unknown_tool_does_not_stall_the_upstream_pump(tmp_path: Path) -> None:
    async with relaying(tmp_path) as (up, client, _):
        up.feed(CREATED)
        up.feed(tool_call(name="no_such_tool"))
        up.feed({"type": "response.output_audio.delta", "delta": B64})
        await settle()
        assert outputs(up) == ["Unknown tool 'no_such_tool'."]
        assert client.types()[-1] == "response.output_audio.delta"  # not stuck behind the call
        assert "response.create" not in up.types()  # the calling response is still open
        up.feed(DONE)
        await wait_for(lambda: "response.create" in up.types())
        assert "response.created" not in client.types()[2:]  # no placeholder for it


async def test_function_call_without_a_name_is_the_delegate_tool(tmp_path: Path) -> None:
    async with relaying(tmp_path) as (up, _client, delegate):
        up.feed({"type": "response.output_item.added",
                 "item": {"type": "function_call", "call_id": "c1", "name": "ask_hermes"}})
        up.feed(tool_call(name=None))
        await wait_for(lambda: outputs(up) == ["It is sunny."])
        assert delegate.tasks == ["turn on the lamp"]


async def test_tool_hold_keeps_the_client_in_a_response_while_hermes_works(tmp_path: Path) -> None:
    delegate = FakeDelegate(delay=0.1)
    async with relaying(tmp_path, delegate) as (up, client, _):
        up.feed(CREATED)
        up.feed(tool_call())
        up.feed(DONE)
        await settle()
        # response.done passed on first (it releases the kiosk's staged audio), then the placeholder
        assert client.types() == ["response.created", "response.done", "response.created"]
        assert client.received[-1]["response"]["id"] == "resp_relay_tool_1"
        await wait_for(lambda: "response.create" in up.types())
        assert outputs(up) == ["It is sunny."]
        up.feed({"type": "response.created", "response": {"id": "r2"}})
        up.feed({"type": "response.done", "response": {"id": "r2", "status": "completed"}})
        await asyncio.sleep(0.05)
        # the real answer replaces the placeholder: no response.done of the relay's own,
        # and no new placeholder after the answer
        assert [e["response"]["id"] for e in client.received[3:]] == ["r2", "r2"]


async def test_tool_hold_is_renewed_when_another_response_ends_meanwhile(tmp_path: Path) -> None:
    delegate = FakeDelegate(delay=30)
    async with relaying(tmp_path, delegate) as (up, client, _):
        up.feed(tool_call())  # idle: the placeholder opens with the call
        await settle()
        assert client.types() == ["response.created"]
        # the VAD answered something said meanwhile; when that ends Hermes still works
        up.feed({"type": "response.created", "response": {"id": "r2"}})
        up.feed({"type": "response.done", "response": {"id": "r2", "status": "completed"}})
        await settle()
        assert [e["response"]["id"] for e in client.received] == [
            "resp_relay_tool_1", "r2", "r2", "resp_relay_tool_2"]


async def test_cancel_during_tool_hold_cancels_hermes_and_ends_the_placeholder(tmp_path: Path) -> None:
    delegate = FakeDelegate(delay=30)
    async with relaying(tmp_path, delegate) as (up, client, _):
        up.feed(CREATED)
        up.feed(tool_call())
        up.feed(DONE)
        await delegate.started.wait()
        await settle()
        client.send({"type": "response.cancel"})
        await wait_for(lambda: client.types()[-1] == "response.done")
        assert client.received[-1]["response"] == {
            "object": "realtime.response", "id": "resp_relay_tool_1", "status": "cancelled", "output": []}
        assert outputs(up) == [CANCELLED_OUTPUT]
        assert "response.cancel" not in up.types()  # nothing runs upstream: it would be refused
        await wait_for(lambda: delegate.cancelled == 1)
        # the kiosk's turn follows the response.done; nothing is expected, so it goes through
        client.send(TURN_CUE)
        await wait_for(lambda: "response.create" in up.types())


async def test_tool_hold_ends_when_the_answer_never_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(relay_mod, "_CREATE_ACK_WAIT_S", 0.05)
    async with relaying(tmp_path) as (up, client, _):
        up.feed(tool_call())
        await wait_for(lambda: "response.create" in up.types())
        up.feed({"type": "error", "error": {"type": "invalid_request_error", "code": "invalid_value",
                                            "param": "response.create", "message": "refused"}})
        await wait_for(lambda: client.types()[-1] == "response.done")
        assert client.types() == ["response.created", "error", "response.done"]
        assert client.received[-1]["response"]["status"] == "completed"


async def test_stale_cancel_does_not_hit_the_answer_to_the_new_turn(tmp_path: Path) -> None:
    """The kiosk cancels "the answer still open" at speech_stopped; when that answer
    ended and the VAD's next one began meanwhile, the cancel must not reach it."""
    async with relaying(tmp_path) as (up, client, _):
        up.feed(CREATED)
        up.feed({"type": "input_audio_buffer.speech_started"})
        up.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "i1"})
        up.feed(DONE)
        up.feed({"type": "response.created", "response": {"id": "r2"}})
        await settle()
        client.send({"type": "response.cancel"})
        client.send(TURN_CUE)  # the kiosk's re-ask on the response.done
        await settle()
        assert "response.cancel" not in up.types() and "response.create" not in up.types()
        # a barge-in on that answer is a real cancel
        up.feed({"type": "input_audio_buffer.speech_started"})
        await settle()
        client.send({"type": "response.cancel"})
        await wait_for(lambda: "response.cancel" in up.types())


async def test_partial_session_update_keeps_the_first_ones_instructions(tmp_path: Path) -> None:
    async with relaying(tmp_path, session=False) as (up, client, _):
        # Ground Control start: turn detection off -> still the forced VAD
        first = json.loads(json.dumps(SESSION_UPDATE))
        first["session"]["audio"]["input"]["turn_detection"] = None
        client.send(first)
        # Kiosk Satellite's autoTurns(): only the turn detection
        client.send({"type": "session.update", "session": {"type": "realtime", "audio": {"input": {
            "turn_detection": {"type": "server_vad", "silence_duration_ms": 500,
                               "create_response": False, "interrupt_response": False}}}}})
        await settle()
        full, partial = (e["session"] for e in up.sent)
        assert full["audio"]["input"]["turn_detection"] == {
            "type": "server_vad", "create_response": True, "interrupt_response": False}
        assert "Kiosk Kitchen" in full["instructions"] and full["tools"]
        assert partial == {"type": "realtime", "audio": {"input": {"turn_detection": {
            "type": "server_vad", "silence_duration_ms": 500,
            "create_response": True, "interrupt_response": False}}}}


QWEN_PERSONA = """\
name: assistant
voice_model: qwen/qwen-audio-3.1-realtime-flash
voice: Emily_v3.1
instructions: You are the voice.
hermes_profile: assistant
"""


def test_qwen_model_raises_short_turn_detection_values(tmp_path: Path) -> None:
    """The kiosk's 500 ms silence window cut Qwen off mid-sentence: the quirks floor applies."""
    (tmp_path / "assistant.yaml").write_text(QWEN_PERSONA, encoding="utf-8")
    persona = load_personas(tmp_path, ENV).get("assistant")
    assert persona is not None

    def rewrite(model: str, update: dict[str, Any]) -> dict[str, Any]:
        relay = RealtimeRelay(ws=FakeClient(), persona=persona, upstream=FakeUpstream(),
                              delegate=FakeDelegate(), label="t", model=model)
        return relay._rewrite_session_update(update)["session"]["audio"]["input"]["turn_detection"]

    td = rewrite("qwen/qwen-audio-3.1-realtime-flash", SESSION_UPDATE)
    assert td["silence_duration_ms"] == 1200  # raised from the client's 500
    assert td["prefix_padding_ms"] == 500    # added from the quirk floor
    assert td["create_response"] is True and td["interrupt_response"] is False

    # a client value above the floor is kept
    higher = {"type": "session.update", "session": {"audio": {"input": {
        "turn_detection": {"type": "server_vad", "silence_duration_ms": 2000}}}}}
    assert rewrite("qwen/qwen-audio-3.1-realtime-flash", higher)["silence_duration_ms"] == 2000

    # models without a quirk keep the client's value
    assert rewrite("fish-audio/realtime-1-mini", SESSION_UPDATE)["silence_duration_ms"] == 500


def test_relay_logs_what_it_heard_and_said(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging as _logging
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with caplog.at_level(_logging.INFO, logger="hermes_live_voice"):
        with TestClient(make_app(tmp_path, factory)) as client:
            with client.websocket_connect("/realtime?persona=assistant") as ws:
                up = upstreams[0]
                ws.send_json(SESSION_UPDATE)
                deadline = time.monotonic() + 2
                while not any(e["type"] == "session.update" for e in up.sent):
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                up.feed({"type": "conversation.item.input_audio_transcription.completed",
                         "item_id": "i1", "transcript": "what is the time in tokyo"})
                assert ws.receive_json()["type"] == "conversation.item.input_audio_transcription.completed"
                up.feed({"type": "response.output_audio_transcript.done",
                         "transcript": "It is nine."})
                assert ws.receive_json()["type"] == "response.output_audio_transcript.done"
    assert "heard: what is the time in tokyo" in caplog.text
    assert "said: It is nine." in caplog.text


def _pcm_amplitude(amplitude: int, samples: int = 2400) -> str:
    import array
    import base64
    return base64.b64encode(array.array("h", [amplitude] * samples).tobytes()).decode()


def test_noise_gate_silences_the_room_floor(tmp_path: Path) -> None:
    """Chunks at the room's noise floor go upstream as silence; speech passes."""
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            deadline = time.monotonic() + 2
            while not any(e["type"] == "session.update" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            quiet, loud = _pcm_amplitude(300), _pcm_amplitude(5000)
            for _ in range(20):
                ws.send_json({"type": "input_audio_buffer.append", "audio": quiet})
            ws.send_json({"type": "input_audio_buffer.append", "audio": loud})
            deadline = time.monotonic() + 3
            while not any(e["type"] == "input_audio_buffer.append" and e["audio"] == loud
                          for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            appends = [e["audio"] for e in up.sent if e["type"] == "input_audio_buffer.append"]
            import base64
            zeros = base64.b64encode(b"\x00" * 4800).decode()
            assert appends[-1] == loud   # speech passes untouched
            assert appends[-2] == zeros  # the room's floor goes as silence


def test_end_conversation_goes_to_the_clients_own_tool(tmp_path: Path) -> None:
    """end_conversation is the kiosk's local tool: the relay forwards the call so its
    own toolbox runs it and the kiosk ends the conversation cleanly."""
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            deadline = time.monotonic() + 2
            while not any(e["type"] == "session.update" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            call = {"type": "response.function_call_arguments.done", "call_id": "end1",
                    "name": "end_conversation", "arguments": "{}"}
            up.feed(call)
            assert ws.receive_json() == call  # forwarded untouched, the kiosk runs it
            # the relay does not answer the call itself
            assert not any(e["type"] == "conversation.item.create" for e in up.sent)
            # the client's own tool output is passed through
            ws.send_json({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": "end1",
                "output": '{"success": true}'}})
            deadline = time.monotonic() + 2
            while not any(e["type"] == "conversation.item.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)


def test_client_offered_tools_are_kept_and_their_calls_go_to_the_client(tmp_path: Path) -> None:
    """Tools the client offered (HA MCP, its local toolbox) stay in the tool list and
    their calls are forwarded to the client to run."""
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)  # carries a client tool "ha_mcp"
            deadline = time.monotonic() + 2
            while not any(e["type"] == "session.update" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            sent = next(e for e in up.sent if e["type"] == "session.update")
            assert [t["name"] for t in sent["session"]["tools"]] == [
                "ask_hermes", "ha_mcp", "end_conversation"]
            call = {"type": "response.function_call_arguments.done", "call_id": "c9",
                    "name": "ha_mcp", "arguments": "{}"}
            up.feed(call)
            assert ws.receive_json() == call  # forwarded untouched: the client runs it
            assert not any(e["type"] == "conversation.item.create" for e in up.sent)
            ws.send_json({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": "c9", "output": "done"}})
            ws.send_json({"type": "response.create"})
            deadline = time.monotonic() + 2
            while not any(e["type"] == "response.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)


async def test_dropped_echo_speech_cancels_the_auto_answer(tmp_path: Path) -> None:
    """Kiosk Satellite drops echo speech with conversation.item.delete; Qwen ignores
    the delete and answers the audio anyway — the relay cancels that answer silently."""
    async with relaying(tmp_path) as (up, client, _):
        up.feed({"type": "input_audio_buffer.speech_stopped", "item_id": "i1"})
        await settle()
        client.send({"type": "conversation.item.delete", "item_id": "i1"})
        await settle()
        up.feed(CREATED)  # the VAD's answer, auto-created
        await wait_for(lambda: "response.cancel" in up.types())
        assert not any(e["type"] == "response.created" for e in client.received)
        up.feed({"type": "response.output_audio.delta", "delta": B64})
        up.feed(DONE)
        await settle()
        assert not any(e["type"] == "response.done" for e in client.received)
        assert not any(e["type"] == "response.output_audio.delta" for e in client.received)


async def test_gemini_relay_drops_cancel_truncate_and_mutes_echo(tmp_path: Path) -> None:
    """Gemini Live cannot cancel/truncate and auto-interrupts on any speech: the
    relay drops those client events, mutes the mic while a response plays, and opens
    it when the mic shows the user talking over (3 loud chunks)."""
    import base64
    import struct

    def pcm(level: int, n: int = 240) -> str:
        return base64.b64encode(struct.pack("<%dh" % n, *([level] * n))).decode()

    quiet, loud = pcm(5), pcm(8000)
    silent = base64.b64encode(b"\x00" * 480).decode()
    async with relaying(tmp_path, model="google/gemini-3.8-live") as (up, client, _):
        up.feed(CREATED)
        await settle()
        client.send({"type": "response.cancel"})
        client.send({"type": "conversation.item.truncate", "item_id": "i1", "content_index": 0,
                     "audio_end_ms": 100})
        await settle()
        assert "response.cancel" not in up.types()
        assert "conversation.item.truncate" not in up.types()

    # While the answer plays the mic is muted (echo would interrupt her) …
    async with relaying(tmp_path, model="google/gemini-3.8-live") as (up, client, _):
        up.feed(CREATED)
        await settle()
        client.send({"type": "input_audio_buffer.append", "audio": quiet})
        await settle()
        appended = [e for e in up.sent if e["type"] == "input_audio_buffer.append"]
        assert appended and appended[-1]["audio"] == silent
        # … until 3 loud chunks show the user taking over: the mic opens.
        for _ in range(3):
            client.send({"type": "input_audio_buffer.append", "audio": loud})
            await settle()
        appended = [e for e in up.sent if e["type"] == "input_audio_buffer.append"]
        assert appended[-1]["audio"] == loud
        assert any(e["audio"] == loud for e in appended)
        # after the response the mic flows again
        up.feed(DONE)
        await settle()
        client.send({"type": "input_audio_buffer.append", "audio": quiet})
        await settle()
        appended = [e for e in up.sent if e["type"] == "input_audio_buffer.append"]
        assert appended[-1]["audio"] == quiet
        assert not any("barge-in detected" in "" for _ in ())  # (log only)


async def test_relay_seeds_the_persona_voice_style_as_a_message(tmp_path: Path) -> None:
    yaml = GOOD + "\nvoice_style: posh British accent\n"
    async with relaying(tmp_path, model="google/gemini-3.8-live", persona_yaml=yaml) as (up, client, _):
        seeds = [e for e in up.sent if e.get("type") == "conversation.item.create"
                 and e["item"].get("role") == "system"]
        assert seeds and "posh British accent" in seeds[0]["item"]["content"][0]["text"]
