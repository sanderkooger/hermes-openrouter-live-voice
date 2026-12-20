"""WS /realtime — the OpenAI Realtime protocol relay for clients like Kiosk Satellite."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from sidecar.pipeline import CANCELLED_OUTPUT

from .fakes import B64, FakeUpstream, wait_for
from .test_app import HERMES_KEY, make_app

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
            assert session["audio"]["input"]["turn_detection"]["interrupt_response"] is True
            # tools replaced by ask_hermes only
            assert [t["name"] for t in session["tools"]] == ["ask_hermes"]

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

            # the next upstream event reaches the client (proves the function call was not forwarded)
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


def test_relay_forwards_response_create_when_idle(tmp_path: Path) -> None:
    """Kiosk's userTurn re-ask: after it cancelled a response, a new response.create is allowed."""
    import time

    upstreams: list[FakeUpstream] = []

    async def factory(persona, settings, model):
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/realtime?persona=assistant") as ws:
            up = upstreams[0]
            ws.send_json(SESSION_UPDATE)
            ws.send_json({"type": "response.create", "event_id": "turn_2"})  # idle -> forwarded
            deadline = time.monotonic() + 2
            while not any(e["type"] == "response.create" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            # response.cancel while idle is dropped (provider would refuse it)
            ws.send_json({"type": "response.cancel"})
            ws.send_json({"type": "input_audio_buffer.append", "audio": B64})
            deadline = time.monotonic() + 2
            while not any(e["type"] == "input_audio_buffer.append" for e in up.sent):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert not any(e["type"] == "response.cancel" for e in up.sent)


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
