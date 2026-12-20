"""POST /api/tts and POST /api/stt — the turn-based helpers behind the Wyoming bridge."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from sidecar.config import Settings, load_personas
from sidecar.main import create_app

from .test_config import ENV, GOOD

OR_KEY = ENV["OPENROUTER_API_KEY_ASSISTANT"]


def make_client(tmp_path: Path, handler) -> TestClient:
    (tmp_path / "assistant.yaml").write_text(GOOD, encoding="utf-8")
    cfg = Settings(personas_dir=tmp_path, hermes_api_base="http://hermes.test:8642")
    app = create_app(cfg, registry=load_personas(tmp_path, ENV),
                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return TestClient(app)


def test_tts_uses_persona_voice_and_returns_pcm(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=b"\x01\x00" * 64, headers={"Content-Type": "audio/pcm"})

    with make_client(tmp_path, handler) as client:
        response = client.post("/api/tts", json={"persona": "assistant", "text": "Hi there"})
    assert response.status_code == 200
    assert response.content == b"\x01\x00" * 64
    assert response.headers["content-type"].startswith("audio/pcm")
    assert calls[0].url == "https://openrouter.ai/api/v1/audio/speech"
    assert calls[0].headers["authorization"] == f"Bearer {OR_KEY}"
    assert json.loads(calls[0].content) == {
        "model": "qwen/qwen-audio-3.1-tts-flash",
        "input": "Hi there",
        "response_format": "pcm",
        "voice": "reese",
    }


def test_tts_voice_override_and_unknown_persona(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=b"\x00\x00")

    with make_client(tmp_path, handler) as client:
        ok = client.post("/api/tts", json={"persona": "assistant", "text": "x", "voice": "Emily_v3.1"})
        missing = client.post("/api/tts", json={"persona": "nobody", "text": "x"})
        bad_voice = client.post("/api/tts", json={"persona": "assistant", "text": "x", "voice": "../evil"})
    assert ok.status_code == 200
    assert json.loads(calls[0].content)["voice"] == "Emily_v3.1"
    assert missing.status_code == 404
    assert bad_voice.status_code == 400


def test_tts_upstream_failure_is_502(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "slow down"})

    with make_client(tmp_path, handler) as client:
        response = client.post("/api/tts", json={"persona": "assistant", "text": "x"})
    assert response.status_code == 502
    assert response.json()["upstream_status"] == 429


def test_stt_sends_wav_and_returns_text(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"text": "hello world", "usage": {"seconds": 1}})

    with make_client(tmp_path, handler) as client:
        response = client.post("/api/stt?persona=assistant", content=b"RIFF....WAVEfmt ")
    assert response.status_code == 200
    assert response.json() == {"text": "hello world"}
    request = calls[0]
    assert request.url == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert request.headers["authorization"] == f"Bearer {OR_KEY}"
    body = request.content
    assert b'name="model"' in body and b"qwen/qwen-audio-3.1-asr-flash" in body
    assert b'filename="audio.wav"' in body
    assert b"RIFF....WAVEfmt " in body


def test_stt_unknown_persona_and_empty_body(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not call upstream")

    with make_client(tmp_path, handler) as client:
        assert client.post("/api/stt?persona=nobody", content=b"x").status_code == 404
        assert client.post("/api/stt?persona=assistant", content=b"").status_code == 400
