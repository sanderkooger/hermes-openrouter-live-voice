from __future__ import annotations

from pathlib import Path

import pytest

from sidecar.config import ConfigError, ModelSelectionError, Settings, env_suffix, load_personas

GOOD = """\
name: assistant
display_name: "Assistant"
voice_model: fish-audio/realtime-1-mini
voice: reese
instructions: |
  You are the voice. Call ask_hermes for real work.
hermes_profile: assistant
"""

MULTI = """\
name: assistant
voice_model: qwen/qwen-audio-3.1-realtime-flash
voice: fallback
models:
  - slug: fish-audio/realtime-1-mini
    label: "Fish Mini"
    voice: reese
    notes: cheap
  - slug: qwen/qwen-audio-3.1-realtime-flash
    voices: [cherry, ethan]
  - slug: google/gemini-live-1
    label: Gemini
instructions: You are the voice. Call ask_hermes for real work.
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
    assert len(item.pop("models")) == 1
    assert item == {"name": "assistant", "display_name": "Assistant",
                    "voice_model": "fish-audio/realtime-1-mini", "delegate_tool": "ask_hermes",
                    "available": True, "default": True, "allow_adhoc": False}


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


# ---- model switching -------------------------------------------------------

def load_one(tmp_path: Path, text: str):
    write(tmp_path, "p.yaml", text)
    return load_personas(tmp_path, ENV)


def test_without_models_there_is_one_default_choice(tmp_path: Path) -> None:
    p = load_one(tmp_path, GOOD).get("assistant")
    assert p is not None and len(p.models) == 1
    only = p.models[0]
    assert (only.slug, only.label, only.voice, only.default) == (
        "fish-audio/realtime-1-mini", "fish-audio/realtime-1-mini", "reese", True)
    assert p.select_model(None) is only and p.select_model("") is only


def test_models_list_default_follows_voice_model(tmp_path: Path) -> None:
    p = load_one(tmp_path, MULTI).get("assistant")
    assert p is not None
    assert [m.slug for m in p.models] == ["fish-audio/realtime-1-mini", "qwen/qwen-audio-3.1-realtime-flash",
                                          "google/gemini-live-1"]
    assert [m.default for m in p.models] == [False, True, False]
    # persona-level fields keep meaning "the default choice"
    assert (p.voice_model, p.voice) == ("qwen/qwen-audio-3.1-realtime-flash", "cherry")
    assert p.default_model is p.models[1] and p.tools_supported
    # entry voice > first of entry voices > persona-level voice
    assert [m.voice for m in p.models] == ["reese", "cherry", "fallback"]
    assert p.models[1].voices == ("cherry", "ethan") and p.models[0].notes == "cheap"
    assert [m.tools_supported for m in p.models] == [True, True, False]


def test_models_list_without_voice_model_defaults_to_first(tmp_path: Path) -> None:
    text = MULTI.replace("voice_model: qwen/qwen-audio-3.1-realtime-flash\n", "").replace("voice: fallback\n", "")
    p = load_one(tmp_path, text).get("assistant")
    assert p is not None
    assert p.voice_model == "fish-audio/realtime-1-mini" and p.voice == "reese"
    assert [m.default for m in p.models] == [True, False, False]
    assert p.models[2].voice is None  # no persona-level voice to fall back to


@pytest.mark.parametrize(
    ("old", "new", "needle"),
    [
        ("voice_model: qwen/qwen-audio-3.1-realtime-flash", "voice_model: openai/gpt-realtime-2.1", "one of the slugs"),
        ("  - slug: google/gemini-live-1", "  - slug: fish-audio/realtime-1-mini", "duplicate slug"),
        ("  - slug: google/gemini-live-1", "  - slug: nomodel", "models.2.slug"),
        ("    label: Gemini", "    label: Gemini\n    voise: typo", "voise"),
        ("    label: Gemini", "    lable: Gemini", "lable"),
    ],
)
def test_invalid_models_lists(tmp_path: Path, old: str, new: str, needle: str) -> None:
    assert old in MULTI
    reg = load_one(tmp_path, MULTI.replace(old, new))
    assert reg.personas == {} and needle in reg.problems[0].problem


def test_empty_models_list_and_neither_model_given(tmp_path: Path) -> None:
    head = "name: assistant\ninstructions: x\nhermes_profile: assistant\n"
    reg = load_one(tmp_path, head + "models: []\n")
    assert "at least one entry" in reg.problems[0].problem
    reg = load_one(tmp_path, head)
    assert "voice_model: required" in reg.problems[0].problem
    reg = load_one(tmp_path, head + "models:\n  - slug: a/b\n")
    assert reg.problems == [] and reg.get("assistant").voice_model == "a/b"


def test_select_model_rules(tmp_path: Path) -> None:
    p = load_one(tmp_path, MULTI).get("assistant")
    assert p is not None
    assert p.select_model("fish-audio/realtime-1-mini") is p.models[0]
    assert p.select_model(" fish-audio/realtime-1-mini ", "reese") is p.models[0]
    picked = p.select_model("fish-audio/realtime-1-mini", "nova")
    assert (picked.slug, picked.voice, picked.configured) == ("fish-audio/realtime-1-mini", "nova", True)
    for unsafe in ("a b", "x" * 65, '"}', "-lead", "é"):
        assert p.select_model("fish-audio/realtime-1-mini", unsafe).voice == "reese"
    assert p.select_model(None, "ethan").slug == "qwen/qwen-audio-3.1-realtime-flash"

    with pytest.raises(ModelSelectionError, match="not configured for persona assistant"):
        p.select_model("openai/gpt-realtime-2.1")
    adhoc = p.select_model("openai/gpt-realtime-2.1", allow_adhoc=True)
    assert (adhoc.slug, adhoc.voice, adhoc.configured, adhoc.default) == ("openai/gpt-realtime-2.1", None, False, False)
    assert p.select_model("openai/gpt-realtime-2.1", "marin", allow_adhoc=True).voice == "marin"
    assert not p.select_model("meta/muse-realtime-voice-1.0", allow_adhoc=True).tools_supported
    for bad in ("noslash", "a/b?x=1", "a/b c", "x" * 200 + "/y"):
        with pytest.raises(ModelSelectionError):
            p.select_model(bad, allow_adhoc=True)
        with pytest.raises(ModelSelectionError) as excinfo:
            p.select_model(bad)
        assert bad not in str(excinfo.value)  # malformed input is never echoed back


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("true", True), ("YES", True), (" on ", True),
                                                 ("0", False), ("false", False), ("", False), ("nope", False)])
def test_allow_adhoc_models_setting(value: str, expected: bool) -> None:
    assert Settings.from_env({"ALLOW_ADHOC_MODELS": value}).allow_adhoc_models is expected
    assert Settings.from_env({}).allow_adhoc_models is False
