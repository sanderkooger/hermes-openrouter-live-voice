from __future__ import annotations

from pathlib import Path

from sidecar import realtime as rt
from sidecar.config import load_personas

ENV = {"OPENROUTER_API_KEY_ASSISTANT": "sk-test-not-a-real-key", "HERMES_API_KEY_ASSISTANT": "hermes-secret"}

BASE = """\
name: assistant
voice_model: qwen/qwen-audio-3.1-realtime-flash
voice: Emily_v3.1
instructions: You are the voice.
hermes_profile: assistant
"""


def _load(tmp_path: Path, text: str):
    (tmp_path / "assistant.yaml").write_text(text, encoding="utf-8")
    reg = load_personas(tmp_path, ENV)
    assert reg.problems == []
    return reg.get("assistant")


def test_qwen_has_slower_default_vad() -> None:
    q = rt.quirks_for("qwen/qwen-audio-3.1-realtime-flash")
    assert q.turn_detection == {
        "type": "server_vad",
        "silence_duration_ms": 1200,
        "prefix_padding_ms": 500,
        "threshold": 0.65,
    }
    assert rt.quirks_for("fish-audio/realtime-1-mini").turn_detection is None


def test_build_session_update_default_and_explicit() -> None:
    default = rt.build_session_update(instructions="x", voice=None)
    assert default["session"]["audio"]["input"]["turn_detection"] == {"type": "server_vad"}
    custom = rt.build_session_update(
        instructions="x", voice=None,
        turn_detection={"type": "server_vad", "silence_duration_ms": 900},
    )
    assert custom["session"]["audio"]["input"]["turn_detection"] == {
        "type": "server_vad", "silence_duration_ms": 900,
    }


def test_persona_turn_detection_roundtrip(tmp_path: Path) -> None:
    p = _load(tmp_path, BASE + "turn_detection: {type: server_vad, silence_duration_ms: 1500}\n")
    assert p.default_model.turn_detection == {"type": "server_vad", "silence_duration_ms": 1500}


def test_model_entry_turn_detection_overrides_persona(tmp_path: Path) -> None:
    text = """\
name: assistant
voice_model: qwen/qwen-audio-3.1-realtime-flash
voice: v
models:
  - slug: qwen/qwen-audio-3.1-realtime-flash
    voice: Emily_v3.1
    turn_detection: {type: server_vad, silence_duration_ms: 900}
  - slug: fish-audio/realtime-1-mini
    voice: reese
instructions: You are the voice.
hermes_profile: assistant
turn_detection: {type: semantic_vad, eagerness: low}
"""
    p = _load(tmp_path, text)
    by = {m.slug: m for m in p.models}
    assert by["qwen/qwen-audio-3.1-realtime-flash"].turn_detection == {
        "type": "server_vad", "silence_duration_ms": 900,
    }
    assert by["fish-audio/realtime-1-mini"].turn_detection == {
        "type": "semantic_vad", "eagerness": "low",
    }


def test_bad_turn_detection_rejected(tmp_path: Path) -> None:
    (tmp_path / "assistant.yaml").write_text(BASE + "turn_detection: {type: bogus}\n", encoding="utf-8")
    reg = load_personas(tmp_path, ENV)
    assert reg.get("assistant") is None
    assert reg.problems and "turn_detection" in reg.problems[0].problem
