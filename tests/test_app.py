"""HTTP/WebSocket surface, the real RealtimeConnection over loopback, and scripts/probe.py."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from sidecar.config import Settings, load_personas
from sidecar.main import RedactingFilter, create_app, origin_allowed, redact
from sidecar.realtime import RealtimeConnection, UpstreamConnectError

from .fakes import B64, PCM, FakeUpstream, fake_realtime_server, wait_for
from .test_config import ENV, GOOD

ROOT = Path(__file__).resolve().parent.parent
OR_KEY, HERMES_KEY = ENV["OPENROUTER_API_KEY_ASSISTANT"], ENV["HERMES_API_KEY_ASSISTANT"]


def make_app(tmp_path: Path, upstream_factory=None, hermes=None, **settings):
    (tmp_path / "assistant.yaml").write_text(GOOD, encoding="utf-8")
    (tmp_path / "broken.yaml").write_text(GOOD.replace("name: assistant", "name: nokey"), encoding="utf-8")
    cfg = Settings(personas_dir=tmp_path, hermes_api_base="http://hermes.test:8642", **settings)
    kwargs = {}
    if upstream_factory:
        kwargs["upstream_factory"] = upstream_factory
    if hermes:
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(hermes))
    return create_app(cfg, registry=load_personas(tmp_path, ENV), **kwargs)


def test_healthz_and_personas_expose_no_secrets(tmp_path: Path) -> None:
    with TestClient(make_app(tmp_path, default_persona="assistant")) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok" and body["personas"] == 1 and body["personas_unavailable"] == 1
        assert body["active_sessions"] == 0

        personas = client.get("/api/personas").json()
        assert personas[0] == {"name": "assistant", "display_name": "Assistant",
                               "voice_model": "fish-audio/realtime-1-mini", "delegate_tool": "ask_hermes",
                               "available": True, "default": True}
        assert personas[1]["available"] is False and "API_KEY_NOKEY" in personas[1]["problem"]
        blob = health.text + json.dumps(personas)
        assert OR_KEY not in blob and HERMES_KEY not in blob and "You are the voice" not in blob


def test_static_client_is_served(tmp_path: Path) -> None:
    with TestClient(make_app(tmp_path)) as client:
        assert "Hermes Voice" in client.get("/").text
        assert client.get("/app.js").status_code == 200
        assert "registerProcessor" in client.get("/worklet.js").text
        assert client.get("/docs").status_code == 404


def test_ws_unknown_and_unavailable_persona(tmp_path: Path) -> None:
    with TestClient(make_app(tmp_path)) as client:
        with client.websocket_connect("/ws?persona=nope") as ws:
            assert ws.receive_json()["message"] == "Unknown persona."
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
        with client.websocket_connect("/ws?persona=nokey") as ws:
            message = ws.receive_json()
            assert message["fatal"] and "API_KEY_NOKEY" in message["message"]


def test_ws_rejects_foreign_origin(tmp_path: Path) -> None:
    with TestClient(make_app(tmp_path)) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws?persona=assistant", headers={"origin": "https://evil.example"}):
                pass


def test_origin_rules() -> None:
    none: frozenset[str] = frozenset()
    assert origin_allowed(None, "voice.lan:8787", none)
    assert origin_allowed("http://voice.lan:8787", "voice.lan:8787", none)
    assert origin_allowed("https://Voice.lan", "voice.lan", none)
    assert not origin_allowed("https://evil.example", "voice.lan:8787", none)
    assert not origin_allowed("http://voice.lan:9999", "voice.lan:8787", none)
    assert origin_allowed("https://evil.example", "voice.lan", frozenset({"https://evil.example"}))


def test_ws_upstream_403_is_reported_helpfully(tmp_path: Path) -> None:
    async def factory(persona, settings):
        raise UpstreamConnectError("handshake rejected", 403)

    with TestClient(make_app(tmp_path, factory)) as client:
        with client.websocket_connect("/ws?persona=assistant") as ws:
            assert ws.receive_json() == {"type": "state", "state": "connecting"}
            message = ws.receive_json()
            assert message["fatal"] and "Realtime access" in message["message"]
        assert client.get("/healthz").json()["active_sessions"] == 0


def test_ws_full_voice_round_trip_with_delegate(tmp_path: Path) -> None:
    upstreams: list[FakeUpstream] = []
    hermes_requests: list[httpx.Request] = []

    async def factory(persona, settings):
        assert persona.openrouter_api_key.get_secret_value() == OR_KEY
        upstreams.append(FakeUpstream())
        return upstreams[-1]

    def hermes(request: httpx.Request) -> httpx.Response:
        hermes_requests.append(request)
        return httpx.Response(200, headers={"X-Hermes-Session-Id": "sess-9"},
                              json={"choices": [{"message": {"content": f"answer {len(hermes_requests)}"}}]})

    with TestClient(make_app(tmp_path, factory, hermes)) as client:
        with client.websocket_connect("/ws?persona=assistant") as ws:
            assert ws.receive_json() == {"type": "state", "state": "connecting"}
            up = upstreams[0]
            up.feed({"type": "session.updated", "session": {}})
            assert ws.receive_json() == {"type": "state", "state": "ready"}
            assert client.get("/healthz").json()["active_sessions"] == 1

            ws.send_bytes(PCM)
            up.feed({"type": "response.created", "response": {"id": "r1"}})
            assert ws.receive_json()["state"] == "responding"
            up.feed({"type": "response.audio.delta", "delta": B64, "response_id": "r1"})
            assert ws.receive_bytes() == PCM

            for n in (1, 2):  # two delegate calls in one voice session
                up.feed({"type": "response.function_call_arguments.done", "call_id": f"c{n}",
                         "name": "ask_hermes", "arguments": json.dumps({"task": f"job {n}"})})
                assert ws.receive_json() == {"type": "tool_call", "name": "ask_hermes", "status": "started"}
                assert ws.receive_json() == {"type": "state", "state": "working"}
                up.feed({"type": "response.done", "response": {"id": "r1"}})
                while True:
                    message = ws.receive_json()
                    if message["type"] == "tool_call":
                        assert message["status"] == "done"
                        break

        # leaving the `with` closed the browser socket -> upstream must be closed (billing stops)
        import time
        deadline = time.monotonic() + 2
        while not up.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert up.closed
        assert client.get("/healthz").json()["active_sessions"] == 0

    assert up.sent[0]["type"] == "session.update"
    assert {"type": "input_audio_buffer.append", "audio": B64} in up.sent
    outputs = [e["item"]["output"] for e in up.sent if e["type"] == "conversation.item.create"]
    assert outputs == ["answer 1", "answer 2"]
    assert [r.url.path for r in hermes_requests] == ["/p/assistant/v1/chat/completions"] * 2
    assert hermes_requests[0].headers["authorization"] == f"Bearer {HERMES_KEY}"
    # second call continues the Hermes session returned by the first
    assert [r.headers.get("x-hermes-session-id") for r in hermes_requests] == [None, "sess-9"]


def test_ws_session_limit(tmp_path: Path) -> None:
    async def factory(persona, settings):
        return FakeUpstream()

    with TestClient(make_app(tmp_path, factory, max_sessions=1)) as client:
        with client.websocket_connect("/ws?persona=assistant") as first:
            assert first.receive_json()["state"] == "connecting"
            with client.websocket_connect("/ws?persona=assistant") as second:
                assert "Too many voice sessions" in second.receive_json()["message"]


def test_redaction() -> None:
    assert "abcdefghijklmnop" not in redact("key sk-or-v1-abcdefghijklmnop used")
    assert "s3cr3t-token" not in redact("Authorization: Bearer s3cr3t-token")
    assert redact("nothing secret here") == "nothing secret here"
    record = logging.LogRecord("x", logging.INFO, "f", 1, "hdr %s", ("Bearer s3cr3t-token",), None)
    RedactingFilter().filter(record)
    assert "s3cr3t-token" not in record.getMessage()


# ---- the real WebSocket client against a loopback fake model ---------------

async def test_realtime_connection_round_trip() -> None:
    async with fake_realtime_server(valid_key="k-123") as (url, received, info):
        conn = await RealtimeConnection.open(base_url=url, model="fish-audio/realtime-1-mini", api_key="k-123")
        assert info["path"] == "/api/alpha/realtime?model=fish-audio/realtime-1-mini"
        await conn.send({"type": "session.update", "session": {}})
        await conn.send({"type": "response.create"})
        types: list[str] = []
        async for event in conn:
            types.append(event["type"])
            if event["type"] == "response.done":
                break
        assert types[:2] == ["session.created", "session.updated"]
        assert "response.output_audio.delta" in types
        await conn.close()
        await wait_for(lambda: len(received) == 2)


async def test_realtime_connection_403_maps_to_connect_error(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    async with fake_realtime_server(valid_key="right") as (url, _received, _info):
        with pytest.raises(UpstreamConnectError) as excinfo:
            await RealtimeConnection.open(base_url=url, model="a/b", api_key="wrong-key-value")
    assert excinfo.value.status == 403
    # (the fake *server* logs the headers it receives; only our client side matters)
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name != "websockets.server")
    assert "wrong-key-value" not in str(excinfo.value) + ours


async def test_realtime_connection_refused() -> None:
    with pytest.raises(UpstreamConnectError) as excinfo:
        await RealtimeConnection.open(base_url="ws://127.0.0.1:1/x", model="a/b", api_key="k", open_timeout=2)
    assert excinfo.value.status is None


# ---- scripts/probe.py ------------------------------------------------------

async def run_probe(url: str, *args: str, key: str | None = "test-key") -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENROUTER_")}
    if key:
        env["OPENROUTER_API_KEY"] = key
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "scripts" / "probe.py"), "fish-audio/realtime-1-mini", "--url", url,
        "--seconds", "10", *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), 20)
    return proc.returncode or 0, out.decode()


@pytest.mark.parametrize("legacy", [False, True])
async def test_probe_passes_against_fake_model(tmp_path: Path, legacy: bool) -> None:
    wav = tmp_path / "out.wav"
    async with fake_realtime_server(legacy_names=legacy) as (url, received, _info):
        code, out = await run_probe(url, "--wav", str(wav))
    assert code == 0, out
    assert out.count("[PASS]") == 4 and "[FAIL]" not in out
    assert wav.stat().st_size > 44
    assert received[0]["session"]["type"] == "realtime"
    assert any(e["type"] == "conversation.item.create" and e["item"].get("type") == "function_call_output"
               for e in received)
    assert "test-key" not in out


async def test_probe_no_tools_and_failures() -> None:
    async with fake_realtime_server() as (url, _received, _info):
        code, out = await run_probe(url, "--no-tools")
        assert code == 0 and out.count("[PASS]") == 2, out
        code, out = await run_probe(url, key="bad")
        assert code == 1 and "HTTP 403" in out and "Global" in out
        code, out = await run_probe(url, key=None)
        assert code == 2 and "OPENROUTER_API_KEY is not set" in out
