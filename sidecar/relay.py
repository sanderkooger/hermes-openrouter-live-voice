"""OpenAI Realtime API relay: one persona over the OpenAI Realtime protocol.

Clients built for OpenAI's Realtime API — Kiosk Satellite's OpenAI provider with a
custom endpoint, or any other OpenAI-realtime client — can drive a persona through
``WS /realtime?persona=<name>``. The relay opens the persona's OpenRouter realtime
session (the same one the web UI uses), keeps the persona's instructions, model and
voice, adds the ``ask_hermes`` tool, and answers its function calls through Hermes.

The client connects, sends its own ``session.update`` (OpenAI schema) and streams
audio with ``input_audio_buffer.append``. The relay rewrites that session update:
instructions stay the persona's (the client's own instructions are appended), the
voice stays the persona's, and the tool list is replaced by ``ask_hermes``. Everything
else — turn detection, transcription, truncation, cancels — passes through unchanged.
Function calls for ``ask_hermes`` are answered here and never shown to the client
(so the client must not offer that tool itself).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket

from . import realtime as rt
from .config import Persona
from .delegate import DelegateResult
from .pipeline import CANCELLED_OUTPUT, Delegate

log = logging.getLogger("hermes_live_voice.relay")

_RESPONSE_IDLE_WAIT_S = 10.0

# Client events OpenRouter's realtime endpoint rejects (probed: conversation.item.delete
# answers invalid_request_error code=invalid_value param=conversation.item.delete).
# Kiosk Satellite sends .delete to drop a speech item it could not use, so the relay
# swallows it instead of letting the provider error surface as a warning.
_UNSUPPORTED_CLIENT_EVENTS = frozenset({"conversation.item.delete", "conversation.item.retrieve"})

# Provider errors caused by the forced-VAD races above; the relay already handled
# the intent (cancel / truncate) and Kiosk Satellite would only warn about them.
_IGNORED_ERROR_PARAMS = frozenset({
    "response.cancel", "conversation.item.truncate", "input_audio_buffer.speech_stopped",
})


@dataclass
class _PendingCall:
    task: asyncio.Task[None]
    output_sent: bool = False


class RealtimeRelay:
    """Bridges one OpenAI-Realtime client to one persona's OpenRouter session."""

    def __init__(self, *, ws: WebSocket, persona: Persona, upstream: Any, delegate: Delegate,
                 label: str) -> None:
        self._ws = ws
        self._persona = persona
        self._up = upstream
        self._delegate = delegate
        self._label = label
        self._tool_name = persona.delegate_tool_name
        self._calls: dict[str, _PendingCall] = {}
        self._seen_calls: set[str] = set()
        self._last_client_type: str | None = None
        # Set while no response is active upstream (a response.create is only
        # accepted when none is running).
        self._idle = asyncio.Event()
        self._idle.set()

    async def run(self) -> str:
        """Bridge until either side closes. Always closes the upstream socket."""
        up_task = asyncio.create_task(self._pump_upstream(), name=f"{self._label}-up")
        down_task = asyncio.create_task(self._pump_client(), name=f"{self._label}-down")
        try:
            done, _ = await asyncio.wait({up_task, down_task}, return_when=asyncio.FIRST_COMPLETED)
            return "upstream_closed" if up_task in done else "client_closed"
        finally:
            # Close upstream FIRST: this is what stops billing.
            await self._up.close()
            tasks = [up_task, down_task, *(c.task for c in self._calls.values())]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._calls.clear()

    # -- client -> upstream

    async def _pump_client(self) -> None:
        while True:
            message = await self._ws.receive()
            if message.get("type") == "websocket.disconnect":
                return
            text = message.get("text")
            if not text:
                continue
            try:
                event = json.loads(text)
            except ValueError:
                continue
            if isinstance(event, dict):
                await self._from_client(event)

    async def _from_client(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype != "input_audio_buffer.append":
            self._last_client_type = str(etype)
        if etype in _UNSUPPORTED_CLIENT_EVENTS:
            log.debug("%s: dropping unsupported client event %s", self._label, etype)
            return
        if etype == "session.update":
            event = self._rewrite_session_update(event)
        elif etype == "response.cancel":
            await self._cancel_calls()
            if self._idle.is_set():
                # No response is running (the forced-VAD answer already ended or
                # never started): Qwen refuses the cancel with invalid_value.
                log.debug("%s: dropping client response.cancel (no active response)", self._label)
                return
        elif etype == "response.create":
            # A response.create with per-response instructions (Kiosk Satellite's
            # speak(), used by HA start_conversation start messages) becomes a
            # system message plus a plain response.create.
            response_cfg = event.get("response")
            instructions = (response_cfg.get("instructions")
                            if isinstance(response_cfg, dict) else None)
            if isinstance(instructions, str) and instructions.strip():
                await self._speak(instructions)
                return
            # Plain turn cue (Kiosk Satellite's userTurn re-ask after it cancelled
            # an auto-started answer): only when nothing is answering already —
            # Qwen refuses a second response.create with invalid_value.
            if not self._idle.is_set():
                log.debug("%s: dropping response.create while a response is active", self._label)
                return
        await self._up.send(event)

    async def _speak(self, instructions: str) -> None:
        """Client asked for one specific spoken answer (kiosk speak()/start message)."""
        await self._up.send({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "system",
                     "content": [{"type": "input_text", "text": instructions}]},
        })
        try:
            await asyncio.wait_for(self._idle.wait(), _RESPONSE_IDLE_WAIT_S)
        except TimeoutError:
            pass
        await self._send_up(rt.build_response_create())

    def _rewrite_session_update(self, event: dict[str, Any]) -> dict[str, Any]:
        """Keep the persona's instructions/voice/tools; keep the client's other settings."""
        session = dict(event.get("session") or {})
        instructions = self._persona.instructions
        client_instructions = str(session.get("instructions") or "").strip()
        if client_instructions:
            instructions = f"{instructions}\n\n{client_instructions}"
        session["instructions"] = instructions
        audio = dict(session.get("audio") or {})
        audio_in = dict(audio.get("input") or {})
        # OpenRouter's realtime endpoint rejects audio.input.transcription ("not
        # supported on this realtime endpoint") — clients that set one (Kiosk
        # Satellite does, for its overlay) must not break the session.
        audio_in.pop("transcription", None)
        # Qwen (Alibaba Model Studio) never finishes a turn when the client sets
        # OpenAI's userTurn mode (create_response: false): no speech_stopped, no
        # response, and the client's own response.create is refused with
        # invalid_value. Force the plain auto-respond VAD the web client uses.
        turns = audio_in.get("turn_detection")
        turns = dict(turns) if isinstance(turns, dict) else {"type": "server_vad"}
        if turns.get("type") in (None, "server_vad", "semantic_vad"):
            turns.setdefault("type", "server_vad")
            turns["create_response"] = True
            turns["interrupt_response"] = True
        audio_in["turn_detection"] = turns
        audio["input"] = audio_in
        output = dict(audio.get("output") or {})
        if self._persona.voice:
            output["voice"] = self._persona.voice
        audio["output"] = output
        session["audio"] = audio
        if "voice" in session and self._persona.voice:  # older flat session shape
            session["voice"] = self._persona.voice
        session["tools"] = [rt.build_delegate_tool(self._tool_name)]
        session["tool_choice"] = "auto"
        session.setdefault("type", "realtime")
        return {"type": "session.update", "session": session}

    async def _cancel_calls(self) -> None:
        """Client interrupted (barge-in sent response.cancel): settle pending tool calls."""
        for call_id, pending in list(self._calls.items()):
            if not pending.task.done():
                pending.task.cancel()
            if not pending.output_sent:
                pending.output_sent = True
                await self._send_up(rt.build_function_call_output(call_id, CANCELLED_OUTPUT))

    # -- upstream -> client

    async def _pump_upstream(self) -> None:
        async for event in self._up:
            await self._from_upstream(event)

    async def _from_upstream(self, event: dict[str, Any]) -> None:
        parsed = rt.parse_server_event(event)
        if isinstance(parsed, rt.ResponseCreated):
            self._idle.clear()
        elif isinstance(parsed, rt.ResponseDone):
            self._idle.set()
        elif isinstance(parsed, rt.UpstreamError):
            raw_err = event.get("error")
            err: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
            param = str(err.get("param") or "")
            # Races the forced-VAD flow creates: a client cancel/truncate that
            # arrives just after the provider already ended the response. The
            # provider answers invalid_value, which Kiosk Satellite would show
            # as a warning; the relay already handled it, so do not pass it on.
            if param in _IGNORED_ERROR_PARAMS:
                log.debug("%s: ignoring upstream error for %s: %s",
                          self._label, param, parsed.message)
                return
            log.warning("%s: upstream error after client %s: %s (code=%s param=%s type=%s)",
                        self._label, self._last_client_type or "?", parsed.message,
                        err.get("code"), param or None, err.get("type"))
        elif isinstance(parsed, rt.FunctionCall):
            await self._on_function_call(parsed)
            return  # never forward tool-call events: the relay owns the tool loop
        await self._send_client(event)

    async def _on_function_call(self, call: rt.FunctionCall) -> None:
        if call.call_id in self._seen_calls:
            return  # arguments.done and output_item.done both report the same call
        self._seen_calls.add(call.call_id)
        name = call.name or ""
        if name != self._tool_name:
            log.warning("%s: model called unknown tool %r", self._label, name)
            await self._send_up(rt.build_function_call_output(call.call_id, f"Unknown tool {name!r}."))
            await self._answer_when_idle()
            return
        task_text = rt.parse_delegate_arguments(call.arguments)
        task = asyncio.create_task(self._run_delegate(call.call_id, task_text),
                                   name=f"{self._label}-delegate")
        self._calls[call.call_id] = _PendingCall(task)

    async def _run_delegate(self, call_id: str, task_text: str) -> None:
        try:
            try:
                result = await self._delegate.ask(task_text)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a delegate bug must not kill the relay
                log.exception("%s: delegate crashed", self._label)
                result = DelegateResult("I couldn't reach the agent just now.", False)
            pending = self._calls.get(call_id)
            if pending is None or pending.output_sent:
                return  # interrupted: _cancel_calls already settled this call
            pending.output_sent = True
            await self._send_up(rt.build_function_call_output(call_id, result.text))
            await self._answer_when_idle()
        finally:
            current = self._calls.get(call_id)
            if current is not None and current.task is asyncio.current_task():
                del self._calls[call_id]

    async def _answer_when_idle(self) -> None:
        try:
            await asyncio.wait_for(self._idle.wait(), _RESPONSE_IDLE_WAIT_S)
        except TimeoutError:
            pass
        await self._send_up(rt.build_response_create())

    # -- send helpers

    async def _send_up(self, event: dict[str, Any]) -> None:
        try:
            await self._up.send(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - upstream may already be gone
            log.debug("%s: upstream send failed for %s", self._label, event.get("type"))

    async def _send_client(self, event: dict[str, Any]) -> None:
        try:
            await self._ws.send_json(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - client may already be gone
            log.debug("%s: client send failed for %s", self._label, event.get("type"))
