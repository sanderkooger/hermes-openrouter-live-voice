"""Message translation (GA schema) and barge-in decision logic. Pure, no I/O."""

from __future__ import annotations

import base64

import pytest

from sidecar import realtime as rt
from sidecar.pipeline import BargeIn, TurnState

PCM = b"\x00\x01\x02\x03"
B64 = base64.b64encode(PCM).decode()


# ---- client events ---------------------------------------------------------

def test_session_update_matches_ga_contract() -> None:
    tool = rt.build_delegate_tool("ask_hermes")
    event = rt.build_session_update(instructions="Be brief.", voice="reese", tools=[tool])
    assert event == {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "instructions": "Be brief.",
            "output_modalities": ["audio"],
            "audio": {
                "input": {"format": {"type": "audio/pcm", "rate": 24000},
                          "turn_detection": {"type": "server_vad"}},
                "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "reese"},
            },
            "tools": [tool],
            "tool_choice": "auto",
        },
    }


def test_session_update_optional_parts() -> None:
    session = rt.build_session_update(instructions="x", voice=None)["session"]
    assert "tools" not in session and "tool_choice" not in session
    assert "voice" not in session["audio"]["output"]
    assert "transcription" not in session["audio"]["input"]
    session = rt.build_session_update(instructions="x", voice=None, transcription_model="whisper-1")["session"]
    assert session["audio"]["input"]["transcription"] == {"model": "whisper-1"}


def test_delegate_tool_schema() -> None:
    tool = rt.build_delegate_tool("ask_hermes")
    assert tool["type"] == "function" and tool["name"] == "ask_hermes"
    assert tool["parameters"]["required"] == ["task"]
    assert tool["parameters"]["properties"]["task"]["type"] == "string"


def test_simple_client_events() -> None:
    assert rt.build_audio_append(PCM) == {"type": "input_audio_buffer.append", "audio": B64}
    assert rt.build_function_call_output("call_1", "hello") == {
        "type": "conversation.item.create",
        "item": {"type": "function_call_output", "call_id": "call_1", "output": "hello"}}
    assert rt.build_response_create() == {"type": "response.create"}
    assert rt.build_response_cancel() == {"type": "response.cancel"}
    assert rt.build_response_cancel("e1") == {"type": "response.cancel", "event_id": "e1"}
    assert rt.build_output_audio_clear("e2") == {"type": "output_audio_buffer.clear", "event_id": "e2"}


def test_realtime_url() -> None:
    assert (rt.realtime_url("wss://openrouter.ai/api/alpha/realtime", "fish-audio/realtime-1-mini")
            == "wss://openrouter.ai/api/alpha/realtime?model=fish-audio/realtime-1-mini")
    assert "&" not in rt.realtime_url("wss://x/y", "a/b&evil=1")


# ---- server events ---------------------------------------------------------

@pytest.mark.parametrize("etype", ["response.audio.delta", "response.output_audio.delta"])
def test_audio_delta_both_spellings(etype: str) -> None:
    event = rt.parse_server_event({"type": etype, "delta": B64, "response_id": "r1"})
    assert event == rt.AudioDelta(PCM, "r1")


def test_audio_delta_malformed_is_ignored() -> None:
    assert isinstance(rt.parse_server_event({"type": "response.audio.delta"}), rt.Ignored)
    assert isinstance(rt.parse_server_event({"type": "response.audio.delta", "delta": 5}), rt.Ignored)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"type": "response.audio_transcript.delta", "delta": "Hi", "response_id": "r"},
         rt.Transcript("assistant", "Hi", False, "r")),
        ({"type": "response.output_audio_transcript.delta", "delta": "Hi"},
         rt.Transcript("assistant", "Hi", False)),
        ({"type": "response.output_audio_transcript.done", "transcript": "Hi there"},
         rt.Transcript("assistant", "Hi there", True)),
        ({"type": "response.output_text.done", "text": "Hi there"},
         rt.Transcript("assistant", "Hi there", True)),
        ({"type": "conversation.item.input_audio_transcription.delta", "delta": "wha"},
         rt.Transcript("user", "wha", False)),
        ({"type": "conversation.item.input_audio_transcription.completed", "transcript": "what time is it"},
         rt.Transcript("user", "what time is it", True)),
        ({"type": "input_audio_buffer.speech_started", "audio_start_ms": 10}, rt.SpeechStarted()),
        ({"type": "input_audio_buffer.speech_stopped"}, rt.SpeechStopped()),
        ({"type": "session.created", "session": {}}, rt.SessionReady()),
        ({"type": "session.updated", "session": {}}, rt.SessionReady()),
        ({"type": "response.created", "response": {"id": "r1"}}, rt.ResponseCreated("r1")),
        ({"type": "response.done", "response": {"id": "r1", "status": "cancelled"}},
         rt.ResponseDone("r1", "cancelled")),
        ({"type": "response.done"}, rt.ResponseDone(None, None)),
        ({"type": "rate_limits.updated"}, rt.Ignored("rate_limits.updated")),
        ({"no": "type"}, rt.Ignored("?")),
    ],
)
def test_server_event_translation(raw: dict, expected: rt.ServerEvent) -> None:
    assert rt.parse_server_event(raw) == expected


def test_function_call_events() -> None:
    done = {"type": "response.function_call_arguments.done", "call_id": "c1", "name": "ask_hermes",
            "arguments": '{"task":"x"}', "response_id": "r1"}
    assert rt.parse_server_event(done) == rt.FunctionCall("c1", "ask_hermes", '{"task":"x"}', "r1")
    # name may be missing here and only present on the output item
    assert rt.parse_server_event({**done, "name": None}).name is None
    added = {"type": "response.output_item.added",
             "item": {"type": "function_call", "call_id": "c1", "name": "ask_hermes"}}
    assert rt.parse_server_event(added) == rt.FunctionCallStarted("c1", "ask_hermes")
    item_done = {"type": "response.output_item.done", "response_id": "r1",
                 "item": {"type": "function_call", "call_id": "c1", "name": "ask_hermes", "arguments": "{}"}}
    assert rt.parse_server_event(item_done) == rt.FunctionCall("c1", "ask_hermes", "{}", "r1")
    message_item = {"type": "response.output_item.done", "item": {"type": "message"}}
    assert isinstance(rt.parse_server_event(message_item), rt.Ignored)
    assert isinstance(rt.parse_server_event({"type": "response.function_call_arguments.done"}), rt.Ignored)


def test_error_event() -> None:
    raw = {"type": "error", "error": {"type": "invalid_request_error", "code": "response_cancel_not_active",
                                      "message": "no active response", "event_id": "hv_cancel_1"}}
    assert rt.parse_server_event(raw) == rt.UpstreamError(
        "no active response", "response_cancel_not_active", "hv_cancel_1")
    assert rt.parse_server_event({"type": "error"}).message == "unknown upstream error"


@pytest.mark.parametrize(
    ("arguments", "task"),
    [
        ('{"task": "turn on the lights"}', "turn on the lights"),
        ('{"query": " weather? "}', "weather?"),
        ('{"something_else": "only string"}', "only string"),
        ('"bare string"', "bare string"),
        ("not json at all", "not json at all"),
        ("", ""),
        ("{}", ""),
        ('{"task": ""}', ""),
        ('{"a": "x", "b": "y"}', '{"a": "x", "b": "y"}'),
    ],
)
def test_parse_delegate_arguments(arguments: str, task: str) -> None:
    assert rt.parse_delegate_arguments(arguments) == task


# ---- model quirks ----------------------------------------------------------

@pytest.mark.parametrize(
    ("model", "tools", "cancel"),
    [
        ("fish-audio/realtime-1-mini", True, True),
        ("openai/gpt-realtime-2.1", True, True),
        ("x-ai/grok-voice", True, True),
        ("qwen/qwen-audio-3.1-realtime-flash", True, True),
        ("elevenlabs/realtime-v1-mini", True, True),
        ("google/gemini-live-1", False, False),
        ("meta/muse-realtime-voice-1.0", False, True),
    ],
)
def test_model_quirks(model: str, tools: bool, cancel: bool) -> None:
    quirks = rt.quirks_for(model)
    assert (quirks.supports_tools, quirks.supports_cancel) == (tools, cancel)


def test_connect_error_messages_are_actionable() -> None:
    assert "Global" in rt.UpstreamConnectError("x", 403).user_message()
    assert "401" in rt.UpstreamConnectError("x", 401).user_message()
    assert "OpenRouter" in rt.UpstreamConnectError("x").user_message()


# ---- barge-in decisions ----------------------------------------------------

def test_barge_in_during_response_cancels_and_mutes() -> None:
    turn = TurnState()
    turn.response_created("r1")
    assert turn.allow_audio("r1")
    assert turn.speech_started() == BargeIn(cancel_response=True, clear_output=True)
    # late deltas of the interrupted response are dropped, with or without an id
    assert not turn.allow_audio("r1")
    assert not turn.allow_audio(None)


def test_barge_in_while_idle_sends_nothing_upstream() -> None:
    turn = TurnState()
    assert turn.speech_started() == BargeIn(cancel_response=False, clear_output=False)
    turn.response_created("r1")
    turn.response_done("r1")
    assert turn.speech_started() == BargeIn(cancel_response=False, clear_output=False)
    assert not turn.muted


def test_next_response_is_audible_again() -> None:
    turn = TurnState()
    turn.response_created("r1")
    turn.speech_started()
    turn.response_done("r1")
    assert not turn.allow_audio(None)  # still nothing new to play
    turn.response_created("r2")
    assert turn.allow_audio("r2") and turn.allow_audio(None)


def test_late_delta_of_cancelled_response_dropped_even_after_new_response_starts() -> None:
    turn = TurnState()
    turn.response_created("r1")
    turn.speech_started()
    turn.response_created("r2")  # new response starts before r1's response.done arrives
    assert not turn.allow_audio("r1")
    assert turn.allow_audio("r2")
    assert turn.is_cancelled("r1")
    turn.response_done("r1")
    assert turn.response_active and turn.response_id == "r2"  # r1's done must not end r2
    assert not turn.is_cancelled("r1")


def test_gemini_live_never_gets_response_cancel() -> None:
    turn = TurnState(rt.quirks_for("google/gemini-live-1"))
    turn.response_created("r1")
    plan = turn.speech_started()
    assert plan.cancel_response is False and plan.clear_output is True
    assert not turn.allow_audio("r1")  # the browser side is muted regardless


def test_response_without_ids() -> None:
    turn = TurnState()
    turn.response_created(None)
    assert turn.speech_started().cancel_response
    assert not turn.allow_audio(None)
    turn.response_done(None)
    assert not turn.response_active
