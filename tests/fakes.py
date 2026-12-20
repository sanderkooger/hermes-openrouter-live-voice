"""Test doubles: in-memory upstream/browser/delegate and a loopback fake realtime server."""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any

from websockets.asyncio.server import serve

from sidecar.delegate import DelegateResult

PCM = b"\x01\x02" * 240
B64 = base64.b64encode(PCM).decode()


class FakeUpstream:
    """In-memory stand-in for RealtimeConnection."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        try:
            # Tests drive this from the main thread while the app loop runs in a
            # worker thread (TestClient), so wake the loop thread-safely.
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    async def send(self, event: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(event)

    def _put(self, item: dict[str, Any] | None) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
        else:
            self._queue.put_nowait(item)

    def feed(self, event: dict[str, Any]) -> None:
        self._put(event)

    def end(self) -> None:
        self._put(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> dict[str, Any]:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self) -> None:
        self.closed = True

    def types(self) -> list[str]:
        return [e["type"] for e in self.sent]


class FakeBrowser:
    def __init__(self) -> None:
        self.audio: list[bytes] = []
        self.events: list[dict[str, Any]] = []
        self._queue: asyncio.Queue[bytes | str | None] = asyncio.Queue()

    async def send_bytes(self, data: bytes) -> None:
        self.audio.append(data)

    async def send_json(self, message: dict[str, Any]) -> None:
        self.events.append(message)

    def feed(self, frame: bytes | str | None) -> None:
        self._queue.put_nowait(frame)

    async def receive(self) -> bytes | str | None:
        return await self._queue.get()

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["type"] == kind]


class FakeDelegate:
    def __init__(self, text: str = "It is sunny.", ok: bool = True, delay: float = 0.0) -> None:
        self.result = DelegateResult(text, ok)
        self.delay = delay
        self.tasks: list[str] = []
        self.cancelled = 0
        self.started = asyncio.Event()

    async def ask(self, task: str) -> DelegateResult:
        self.tasks.append(task)
        self.started.set()
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return self.result


async def settle(rounds: int = 20) -> None:
    """Let pending tasks run."""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


@asynccontextmanager
async def fake_realtime_server(*, valid_key: str = "test-key", legacy_names: bool = False):
    """A loopback WebSocket server that behaves like a tool-calling realtime model.

    Yields ``(base_url, received_events, request_info)``. No external network involved.
    """
    received: list[dict[str, Any]] = []
    info: dict[str, Any] = {}
    audio_type = "response.audio.delta" if legacy_names else "response.output_audio.delta"
    text_type = ("response.audio_transcript.delta" if legacy_names
                 else "response.output_audio_transcript.delta")

    def process_request(connection, request):
        info["path"] = request.path
        if request.headers.get("Authorization") != f"Bearer {valid_key}":
            return connection.respond(HTTPStatus.FORBIDDEN, "forbidden\n")
        return None

    async def handler(ws) -> None:
        state = {"tools": False, "responses": 0, "tool_done": False}

        async def emit(event: dict[str, Any]) -> None:
            await ws.send(json.dumps(event))

        async def speak(rid: str) -> None:
            await emit({"type": "response.created", "response": {"id": rid}})
            await emit({"type": text_type, "response_id": rid, "delta": "It is sunny."})
            for _ in range(3):
                await emit({"type": audio_type, "response_id": rid, "delta": B64})
            await emit({"type": "response.done", "response": {"id": rid, "status": "completed"}})

        await emit({"type": "session.created", "session": {}})
        async for raw in ws:
            event = json.loads(raw)
            received.append(event)
            etype = event["type"]
            if etype == "session.update":
                state["tools"] = bool(event["session"].get("tools"))
                await emit({"type": "session.updated", "session": {}})
            elif etype == "conversation.item.create" and event["item"]["type"] == "function_call_output":
                state["tool_done"] = True
            elif etype == "response.create":
                state["responses"] += 1
                rid = f"resp_{state['responses']}"
                if state["tools"] and not state["tool_done"]:
                    name = received[0]["session"]["tools"][0]["name"]
                    await emit({"type": "response.created", "response": {"id": rid}})
                    await emit({"type": "response.function_call_arguments.done", "response_id": rid,
                                "call_id": "call_1", "name": name,
                                "arguments": json.dumps({"task": "probe"})})
                    await emit({"type": "response.done", "response": {"id": rid, "status": "completed"}})
                else:
                    await speak(rid)
            elif etype == "response.cancel":
                await emit({"type": "error", "error": {
                    "code": "response_cancel_not_active", "message": "no active response",
                    "event_id": event.get("event_id")}})

    async with serve(handler, "127.0.0.1", 0, process_request=process_request) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/api/alpha/realtime", received, info
