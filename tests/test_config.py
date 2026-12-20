from __future__ import annotations

from pathlib import Path

import pytest

from sidecar.config import ConfigError, Settings, env_suffix, load_personas

GOOD = """\
name: assistant
display_name: "Assistant"
voice_model: fish-audio/realtime-1-mini
voice: reese
instructions: |
  You are the voice. Call ask_hermes for real work.
hermes_profile: assistant
"""

ENV = {"OPENROUTER_API_KEY_ASSISTANT": "sk-or-v1-persona", "HERMES_API_KEY_ASSISTANT": "hermes-secret-key"}


def write(tmp_path: Path, name: str, text: str) -> None:
    (tmp_path / name).write_text(text, encoding="utf-8")


def test_loads_valid_persona_with_defaults(tmp_path: Path) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    reg = load_personas(tmp_path, ENV)
    assert reg.problems == []
    p = reg.get("assistant")
    assert p is not None
    assert p.display_name == "Assistant"
    assert p.voice == "reese"
    assert p.delegate_tool_name == "ask_hermes"
    assert p.delegate_timeout_s == 300
    assert p.transcription_model is None
    assert p.openrouter_api_key.get_secret_value() == "sk-or-v1-persona"
    assert p.hermes_api_key.get_secret_value() == "hermes-secret-key"


def test_openrouter_key_falls_back_to_global(tmp_path: Path) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    env = {"OPENROUTER_API_KEY": "sk-or-v1-global", "HERMES_API_KEY_ASSISTANT": "hermes-secret-key"}
    p = load_personas(tmp_path, env).get("assistant")
    assert p is not None and p.openrouter_api_key.get_secret_value() == "sk-or-v1-global"


def test_persona_key_wins_over_global(tmp_path: Path) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    p = load_personas(tmp_path, {**ENV, "OPENROUTER_API_KEY": "sk-or-v1-global"}).get("assistant")
    assert p is not None and p.openrouter_api_key.get_secret_value() == "sk-or-v1-persona"


def test_missing_hermes_key_makes_persona_unavailable(tmp_path: Path) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    reg = load_personas(tmp_path, {"OPENROUTER_API_KEY": "sk-or-v1-global"})
    assert reg.get("assistant") is None
    assert reg.problems[0].problem == "HERMES_API_KEY_ASSISTANT is not set"
    public = reg.public_list()
    assert public[0]["available"] is False and public[0]["name"] == "assistant"


def test_missing_openrouter_key(tmp_path: Path) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    reg = load_personas(tmp_path, {"HERMES_API_KEY_ASSISTANT": "hermes-secret-key"})
    assert "OPENROUTER_API_KEY_ASSISTANT" in reg.problems[0].problem


@pytest.mark.parametrize("placeholder", ["", "   ", "sk-or-v1-...", "<the profile's API_SERVER_KEY>"])
def test_env_example_placeholders_count_as_unset(tmp_path: Path, placeholder: str) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    reg = load_personas(tmp_path, {**ENV, "HERMES_API_KEY_ASSISTANT": placeholder})
    assert reg.get("assistant") is None


def test_env_suffix_and_hyphenated_names(tmp_path: Path) -> None:
    assert env_suffix("my-bot") == "MY_BOT"
    write(tmp_path, "x.yaml", GOOD.replace("name: assistant", "name: my-bot"))
    env = {"OPENROUTER_API_KEY_MY_BOT": "sk-or-v1-a", "HERMES_API_KEY_MY_BOT": "hermes-secret-key"}
    assert load_personas(tmp_path, env).get("my-bot") is not None


@pytest.mark.parametrize(
    ("old", "new", "needle"),
    [
        ("name: assistant", "name: Assistant", "name"),
        ("name: assistant", "name: ../x", "name"),
        ("voice_model: fish-audio/realtime-1-mini", "voice_model: nomodel", "voice_model"),
        ("hermes_profile: assistant", "hermes_profile: ../../etc", "hermes_profile"),
        ("hermes_profile: assistant", "hermes_profile: a/b", "hermes_profile"),
        ("voice: reese", "voice: reese\nvoise: typo", "voise"),
        ("voice: reese", "voice: reese\ndelegate_timeout_s: 0", "delegate_timeout_s"),
        ("hermes_profile: assistant", "", "hermes_profile"),
    ],
)
def test_invalid_persona_files_are_reported_not_fatal(tmp_path: Path, old: str, new: str, needle: str) -> None:
    write(tmp_path, "bad.yaml", GOOD.replace(old, new))
    reg = load_personas(tmp_path, ENV)
    assert reg.personas == {}
    assert needle in reg.problems[0].problem


def test_broken_yaml_and_non_mapping(tmp_path: Path) -> None:
    write(tmp_path, "a.yaml", "name: [unclosed")
    write(tmp_path, "b.yaml", "- just\n- a list\n")
    write(tmp_path, "c.txt", "ignored")
    reg = load_personas(tmp_path, ENV)
    assert len(reg.problems) == 2 and reg.personas == {}


def test_duplicate_names_keep_first(tmp_path: Path) -> None:
    write(tmp_path, "a.yaml", GOOD)
    write(tmp_path, "b.yml", GOOD)
    reg = load_personas(tmp_path, ENV)
    assert list(reg.personas) == ["assistant"]
    assert "duplicate" in reg.problems[0].problem


def test_missing_directory_is_empty_registry(tmp_path: Path) -> None:
    reg = load_personas(tmp_path / "nope", ENV)
    assert reg.personas == {} and reg.problems == []


def test_public_view_never_contains_secrets_or_instructions(tmp_path: Path) -> None:
    write(tmp_path, "assistant.yaml", GOOD)
    reg = load_personas(tmp_path, ENV)
    persona = reg.get("assistant")
    blob = repr(reg.public_list("assistant")) + repr(persona) + str(persona)
    assert "sk-or-v1-persona" not in blob and "hermes-secret-key" not in blob
    item = reg.public_list("assistant")[0]
    assert item == {"name": "assistant", "display_name": "Assistant",
                    "voice_model": "fish-audio/realtime-1-mini", "delegate_tool": "ask_hermes",
                    "available": True, "default": True}


def test_toolless_model_reports_no_delegate_tool(tmp_path: Path) -> None:
    write(tmp_path, "g.yaml", GOOD.replace("fish-audio/realtime-1-mini", "google/gemini-live-1"))
    assert load_personas(tmp_path, ENV).public_list()[0]["delegate_tool"] is None


def test_shipped_example_persona_is_valid() -> None:
    reg = load_personas(Path(__file__).resolve().parent.parent / "personas", ENV)
    assert reg.problems == [] and reg.get("assistant") is not None


def test_settings_defaults_and_overrides() -> None:
    s = Settings.from_env({})
    assert (s.port, s.hermes_api_base, str(s.personas_dir)) == (8787, "http://host.docker.internal:8642", "personas")
    assert s.realtime_url == "wss://openrouter.ai/api/alpha/realtime"
    s = Settings.from_env({"PORT": "9000", "HERMES_API_BASE": "http://10.0.0.2:8642/", "PERSONAS_DIR": "/p",
                           "DEFAULT_PERSONA": "assistant", "ALLOWED_ORIGINS": "https://Voice.example/, http://x:1"})
    assert s.port == 9000 and s.hermes_api_base == "http://10.0.0.2:8642" and s.default_persona == "assistant"
    assert s.allowed_origins == {"https://voice.example", "http://x:1"}


@pytest.mark.parametrize("env", [{"PORT": "abc"}, {"PORT": "0"}, {"HERMES_API_BASE": "ftp://x"},
                                 {"LOG_LEVEL": "LOUD"}, {"OPENROUTER_REALTIME_URL": "https://x"}])
def test_settings_reject_bad_values(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_env(env)
