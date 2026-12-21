"""OpenRouter Realtime (alpha) protocol client — OpenAI Realtime GA event schema.

This module is deliberately split in two:

* **pure functions** that build client events and normalise server events
  (:func:`build_session_update`, :func:`parse_server_event`, ...). No I/O, fully
  unit-testable.
* :class:`RealtimeConnection`, a thin WebSocket wrapper around them.

Nothing in here knows about browsers, Hermes or FastAPI.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import websockets
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

log = logging.getLogger(__name__)

# The websockets library logs the full opening handshake — including the
# Authorization header — at DEBUG. Give it a dedicated logger pinned to WARNING so
# the API key cannot reach the logs whatever the application's log level is.
_ws_log = logging.getLogger("hermes_live_voice.upstream_ws")
_ws_log.setLevel(logging.WARNING)

SAMPLE_RATE = 24_000
PCM_FORMAT: dict[str, Any] = {"type": "audio/pcm", "rate": SAMPLE_RATE}

Event = dict[str, Any]


# --------------------------------------------------------------------------- quirks


@dataclass(frozen=True)
class ModelQuirks:
    """Per-model deviations from the GA schema (see docs/configuration.md)."""

    supports_tools: bool = True
    supports_cancel: bool = True
    # Default ``audio.input.turn_detection`` when the persona YAML sets none.
    turn_detection: dict[str, Any] | None = None


_NO_TOOLS_NO_CANCEL = ModelQuirks(supports_tools=False, supports_cancel=False)
_NO_TOOLS = ModelQuirks(supports_tools=False)
# Qwen's server VAD ends a turn far too eagerly on the bare default and cuts a
# sentence mid-thought. The GA server_vad knobs (OpenRouter realtime docs) give
# the speaker room to pause.
_QWEN_TURN_DETECTION = {
    "type": "server_vad",
    "silence_duration_ms": 1200,
    "prefix_padding_ms": 500,
}
_QWEN = ModelQuirks(turn_detection=_QWEN_TURN_DETECTION)
_DEFAULT = ModelQuirks()


def quirks_for(model: str) -> ModelQuirks:
    slug = model.lower()
    if slug.startswith("google/gemini-live"):
        # Ignores tools; rejects response.cancel (sending audio is the interrupt).
        return _NO_TOOLS_NO_CANCEL
    if slug.startswith("meta/muse"):
        return _NO_TOOLS
    if slug.startswith("qwen/"):
        return _QWEN
    return _DEFAULT


# ------------------------------------------------------------------ client events


def realtime_url(base: str, model: str) -> str:
    return f"{base}?model={quote(model, safe='/')}"


def build_delegate_tool(name: str, description: str | None = None) -> Event:
    return {
        "type": "function",
        "name": name,
        "description": description
        or (
            "Delegate to the real agent behind this voice. Use it for anything that needs "
            "real work: actions, tools, looking things up, questions about the user's "
            "systems/files/memory, or tasks. Returns the agent's answer as text for you to "
            "say out loud. It can take a while; tell the user you are on it first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": (
                        "The user's request, self-contained and in full detail, phrased as "
                        "an instruction to the agent."
                    ),
                }
            },
            "required": ["task"],
        },
    }


def build_session_update(
    *,
    instructions: str,
    voice: str | None,
    tools: list[Event] | None = None,
    transcription_model: str | None = None,
    turn_detection: dict[str, Any] | None = None,
) -> Event:
    """``session.update`` in the GA shape.

    ``session.type: "realtime"`` is part of the GA schema and *required* by
    ``openai/gpt-realtime-2.1``; it is sent for every model. Tools are declared
    here only (never per response): ``x-ai/grok-voice`` and ``elevenlabs/*``
    ignore per-response tools/instructions.

    ``turn_detection`` is passed through as given (GA ``server_vad`` /
    ``semantic_vad`` plus ``threshold``, ``prefix_padding_ms``,
    ``silence_duration_ms``, ``create_response``, ``interrupt_response``,
    ``eagerness``); the bare default is a plain ``server_vad``.
    """
    audio_in: Event = {
        "format": dict(PCM_FORMAT),
        "turn_detection": dict(turn_detection) if turn_detection is not None else {"type": "server_vad"},
    }
    if transcription_model:
        audio_in["transcription"] = {"model": transcription_model}
    audio_out: Event = {"format": dict(PCM_FORMAT)}
    if voice:
        audio_out["voice"] = voice
    session: Event = {
        "type": "realtime",
        "instructions": instructions,
        "output_modalities": ["audio"],
        "audio": {"input": audio_in, "output": audio_out},
    }
    if tools:
        session["tools"] = tools
        session["tool_choice"] = "auto"
    return {"type": "session.update", "session": session}


def build_audio_append(pcm: bytes) -> Event:
    return {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii")}


def build_function_call_output(call_id: str, output: str) -> Event:
    return {
        "type": "conversation.item.create",
        "item": {"type": "function_call_output", "call_id": call_id, "output": output},
    }


def build_text_message(text: str, role: str = "system") -> Event:
    """A conversation message item (no audio): used to seed a style instruction.

    Voice models take accent cues more reliably from conversation text than from
    the session's system instructions (observed with Gemini Live via OpenRouter).
    """
    return {
        "type": "conversation.item.create",
        "item": {"type": "message", "role": role,
                 "content": [{"type": "input_text", "text": text}]},
    }


def build_response_create() -> Event:
    return {"type": "response.create"}


def build_response_cancel(event_id: str | None = None) -> Event:
    event: Event = {"type": "response.cancel"}
    if event_id:
        event["event_id"] = event_id
    return event


def build_output_audio_clear(event_id: str | None = None) -> Event:
    event: Event = {"type": "output_audio_buffer.clear"}
    if event_id:
        event["event_id"] = event_id
    return event


# ------------------------------------------------------------------ server events


@dataclass(frozen=True)
class SessionReady:
    pass


@dataclass(frozen=True)
class SpeechStarted:
    pass


@dataclass(frozen=True)
class SpeechStopped:
    pass


@dataclass(frozen=True)
class ResponseCreated:
    response_id: str | None


@dataclass(frozen=True)
class ResponseDone:
    response_id: str | None
    status: str | None


@dataclass(frozen=True)
class AudioDelta:
    pcm: bytes
    response_id: str | None


@dataclass(frozen=True)
class Transcript:
    role: str  # "user" | "assistant"
    text: str
    final: bool
    response_id: str | None = None


@dataclass(frozen=True)
class FunctionCallStarted:
    """A function_call output item appeared (carries the name before arguments finish)."""

    call_id: str
    name: str


@dataclass(frozen=True)
class FunctionCall:
    call_id: str
    name: str | None
    arguments: str
    response_id: str | None


@dataclass(frozen=True)
class UpstreamError:
    message: str
    code: str | None
    event_id: str | None  # id of the *client* event that caused it, when known


@dataclass(frozen=True)
class Ignored:
    type: str


ServerEvent = (
    SessionReady | SpeechStarted | SpeechStopped | ResponseCreated | ResponseDone | AudioDelta
    | Transcript | FunctionCallStarted | FunctionCall | UpstreamError | Ignored
)

# GA names first; the pre-GA aliases are accepted too because providers behind
# OpenRouter are not uniform about which spelling they emit.
_AUDIO_DELTA = frozenset({"response.output_audio.delta", "response.audio.delta"})
_ASSISTANT_TEXT_DELTA = frozenset({
    "response.output_audio_transcript.delta", "response.audio_transcript.delta",
    "response.output_text.delta", "response.text.delta",
})
_ASSISTANT_TEXT_DONE = frozenset({
    "response.output_audio_transcript.done", "response.audio_transcript.done",
    "response.output_text.done", "response.text.done",
})
_USER_TEXT_DELTA = "conversation.item.input_audio_transcription.delta"
_USER_TEXT_DONE = "conversation.item.input_audio_transcription.completed"


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def parse_server_event(event: Event) -> ServerEvent:
    """Normalise one upstream JSON event. Never raises on malformed input."""
    etype = event.get("type")
    if not isinstance(etype, str):
        return Ignored("?")

    if etype in _AUDIO_DELTA:
        raw = event.get("delta")
        if not isinstance(raw, str):
            return Ignored(etype)
        try:
            pcm = base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError):
            return Ignored(etype)
        return AudioDelta(pcm, _str(event.get("response_id")))

    if etype == "input_audio_buffer.speech_started":
        return SpeechStarted()
    if etype == "input_audio_buffer.speech_stopped":
        return SpeechStopped()

    if etype in ("session.created", "session.updated"):
        return SessionReady()

    if etype in ("response.created", "response.done"):
        resp = event.get("response") if isinstance(event.get("response"), dict) else {}
        rid = _str(resp.get("id"))
        if etype == "response.created":
            return ResponseCreated(rid)
        return ResponseDone(rid, _str(resp.get("status")))

    if etype in _ASSISTANT_TEXT_DELTA:
        return Transcript("assistant", str(event.get("delta") or ""), False, _str(event.get("response_id")))
    if etype in _ASSISTANT_TEXT_DONE:
        text = event.get("transcript") if "transcript" in event else event.get("text")
        return Transcript("assistant", str(text or ""), True, _str(event.get("response_id")))
    if etype == _USER_TEXT_DELTA:
        return Transcript("user", str(event.get("delta") or ""), False)
    if etype == _USER_TEXT_DONE:
        return Transcript("user", str(event.get("transcript") or ""), True)

    if etype == "response.function_call_arguments.done":
        call_id = _str(event.get("call_id"))
        if not call_id:
            return Ignored(etype)
        return FunctionCall(
            call_id, _str(event.get("name")), str(event.get("arguments") or ""),
            _str(event.get("response_id")),
        )

    if etype in ("response.output_item.added", "response.output_item.done"):
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "function_call":
            call_id, name = _str(item.get("call_id")), _str(item.get("name"))
            if call_id and name:
                if etype.endswith(".done"):
                    # Fallback for providers that skip function_call_arguments.done.
                    return FunctionCall(
                        call_id, name, str(item.get("arguments") or ""),
                        _str(event.get("response_id")),
                    )
                return FunctionCallStarted(call_id, name)
        return Ignored(etype)

    if etype == "error":
        err = event.get("error") if isinstance(event.get("error"), dict) else {}
        message = _str(err.get("message")) or _str(event.get("message")) or "unknown upstream error"
        return UpstreamError(message[:500], _str(err.get("code")) or _str(err.get("type")),
                             _str(err.get("event_id")))

    return Ignored(etype)


def parse_delegate_arguments(arguments: str) -> str:
    """Extract the task text from a function call's JSON ``arguments`` string.

    Voice models are sloppy: tolerate other key names, bare strings and invalid JSON.
    """
    arguments = (arguments or "").strip()
    if not arguments:
        return ""
    try:
        data = json.loads(arguments)
    except ValueError:
        return arguments
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        for key in ("task", "request", "query", "question", "prompt", "input", "message"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        strings = [v.strip() for v in data.values() if isinstance(v, str) and v.strip()]
        if len(strings) == 1:
            return strings[0]
        if not strings and all(v is None or isinstance(v, str) for v in data.values()):
            return ""
        return json.dumps(data, ensure_ascii=False)
    return arguments


# ------------------------------------------------------------------- connection


class UpstreamConnectError(Exception):
    """The realtime WebSocket could not be opened. ``status`` is the HTTP status, if any."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    def user_message(self) -> str:
        if self.status == 401:
            return "OpenRouter rejected the API key (401). Check the persona's OpenRouter key."
        if self.status == 403:
            return ("OpenRouter refused the realtime connection (403). The key needs Realtime "
                    "access and the Global data region.")
        if self.status == 429:
            return ("OpenRouter is rate limiting (429). You may have hit the limit of 5 "
                    "concurrent realtime sessions.")
        if self.status:
            return f"OpenRouter refused the realtime connection (HTTP {self.status})."
        return "Could not connect to OpenRouter Realtime."


class RealtimeConnection:
    """One upstream realtime WebSocket. Sends/receives JSON events (dicts)."""

    def __init__(self, ws: ClientConnection) -> None:
        self._ws = ws
        self._send_lock = asyncio.Lock()

    @classmethod
    async def open(
        cls, *, base_url: str, model: str, api_key: str, open_timeout: float = 15.0
    ) -> RealtimeConnection:
        url = realtime_url(base_url, model)
        try:
            ws = await connect(
                url,
                additional_headers={"Authorization": f"Bearer {api_key}"},
                open_timeout=open_timeout,
                max_size=8 * 1024 * 1024,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=2,
                logger=_ws_log,
            )
        except InvalidStatus as exc:
            # Never include exc itself: keep handshake details (headers) out of logs.
            raise UpstreamConnectError(
                f"handshake rejected with HTTP {exc.response.status_code}", exc.response.status_code
            ) from None
        except (OSError, TimeoutError, websockets.WebSocketException) as exc:
            raise UpstreamConnectError(f"connect failed: {type(exc).__name__}") from None
        return cls(ws)

    async def send(self, event: Event) -> None:
        async with self._send_lock:
            await self._ws.send(json.dumps(event, separators=(",", ":")))

    async def __aiter__(self) -> AsyncIterator[Event]:
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
        except ConnectionClosed:
            return

    async def close(self) -> None:
        try:
            await self._ws.close()
        except Exception:  # noqa: BLE001 - closing must never raise
            log.debug("upstream close failed", exc_info=True)
