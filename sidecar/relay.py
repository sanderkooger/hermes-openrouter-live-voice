"""OpenAI Realtime API relay: one persona over the OpenAI Realtime protocol.

Clients built for OpenAI's Realtime API — Kiosk Satellite's OpenAI provider with a
custom endpoint, or any other OpenAI-realtime client — can drive a persona through
``WS /realtime?persona=<name>``. The relay opens the persona's OpenRouter realtime
session (the same one the web UI uses), keeps the persona's instructions, model and
voice, adds the ``ask_hermes`` tool, and answers its function calls through Hermes.

The client connects, sends its own ``session.update`` (OpenAI schema) and streams
audio with ``input_audio_buffer.append``. The relay rewrites that session update:
instructions stay the persona's (the client's own instructions are appended), the
voice stays the persona's, the tool list is replaced by ``ask_hermes`` and the turn
detection is forced to an auto-responding server VAD (the only mode Qwen answers in).

Because the provider now takes the turns, the relay also owns ``response.create``:
it tracks whether a response is running or about to start and forwards, delays or
drops the client's own turn cues accordingly (see :meth:`RealtimeRelay._from_client`).
Function calls for ``ask_hermes`` are answered here and never shown to the client
(so the client must not offer that tool itself). While Hermes works the client is
shown a placeholder response ("tool hold") so it does not take the pause for the end
of the conversation.
"""

from __future__ import annotations

import array
import asyncio
import base64
import json
import logging
import math
import os
import sys
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket

from . import realtime as rt
from .config import Persona
from .delegate import DelegateResult
from .pipeline import CANCELLED_OUTPUT, Delegate

log = logging.getLogger("hermes_live_voice.relay")

# How long a response.create of the relay's own waits for a running response to end.
# A tool answer waits longer: an answer to something the user said meanwhile may
# still be streaming, and a response.create sent over it is refused and never retried.
_SPEAK_IDLE_WAIT_S = 10.0
_TOOL_IDLE_WAIT_S = 30.0
# After the provider reports speech_stopped its forced VAD starts the answer itself;
# until response.created arrives (or this long passes) a client turn cue is held back.
_AUTO_RESPONSE_WAIT_S = 3.0
# How long a forwarded response.create may take to show up as response.created.
_CREATE_ACK_WAIT_S = 5.0
# A client response.cancel this soon after the answer to the user's turn started,
# with no speech since, was meant for the answer before it (see _stale_cancel).
_STALE_CANCEL_S = 1.0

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

# Noise gate for the incoming microphone audio. Qwen's server VAD answers whatever
# it hears as a turn — background noise comes out as an empty transcript and the
# "I'm here. What can I do for you?" greeting. Chunks below this multiple of the
# room's floor (a low percentile of the last seconds) go to the provider as
# silence, so its VAD stays quiet. NOISE_GATE=0 turns it off.
_GATE_FACTOR = 2.0
_GATE_WINDOW = 120       # chunks kept for the room's floor (~2-12 s of audio)
_GATE_MIN_CHUNKS = 15    # enough history to know the room before gating
_GATE_ABS_MIN = 25.0     # rms below this: the room is silent, gate nothing
_NOISE_GATE = os.environ.get("NOISE_GATE", "1").strip().lower() not in ("0", "false", "no", "off")

# Gemini Live has no cancel: new audio interrupts it. The relay keeps the mic
# muted while an answer plays (the kiosk sends her own echo) and reopens it when
# the microphone shows real speech well above the echo/room floor. Thresholds
# mirror Kiosk Satellite's talk-over rule (bargeInLevel 1200, 3 chunks, 3x echo).
_GEMINI_BARGE_LEVEL = float(os.environ.get("GEMINI_BARGE_LEVEL", "1200"))
_GEMINI_BARGE_CHUNKS = 3
_GEMINI_ECHO_MARGIN = 3.0
# After a barge the mic stays open this long past the last loud chunk (so the rest
# of the sentence is heard, and her next answer can be muted again).
_GEMINI_LISTEN_HOLD_S = float(os.environ.get("GEMINI_LISTEN_HOLD_S", "0.6"))

# Kiosk Satellite drops a speech item it judged not the user (its own echo while
# talking over an answer) with conversation.item.delete. Qwen ignores the delete
# and may answer that audio anyway: inside this window an auto-created response is
# cancelled and its events are kept from the client.
_DROP_ECHO_WINDOW_S = 2.0

# The kiosk's own local tool ("Call it when the user says goodbye, thanks you and is
# done, or asks you to stop listening. Say a short goodbye in the same response.").
# The relay's tool list replaces the client's, so it offers this one itself and ends
# the websocket after the goodbye: Kiosk Satellite ends the conversation on close.
_END_CONVERSATION_TOOL = {
    "type": "function",
    "name": "end_conversation",
    "description": ("End the voice conversation. Call it when the user says goodbye, "
                    "thanks you and is done, or asks you to stop listening. "
                    "Say a short goodbye in the same response."),
    "parameters": {"type": "object", "properties": {}},
}


@dataclass
class _PendingCall:
    task: asyncio.Task[None]
    output_sent: bool = False
    answering: bool = False  # the response.create for its output went out


class RealtimeRelay:
    """Bridges one OpenAI-Realtime client to one persona's OpenRouter session."""

    def __init__(self, *, ws: WebSocket, persona: Persona, upstream: Any, delegate: Delegate,
                 label: str, model: str | None = None) -> None:
        self._ws = ws
        self._persona = persona
        self._up = upstream
        self._delegate = delegate
        self._label = label
        self._model = model or ""
        self._style_seeded = False
        # Gemini Live (OpenRouter translation) cannot cancel or truncate a response
        # (new audio interrupts it) and it auto-interrupts on any speech it hears —
        # including the client's own echo unless we mute the mic while it speaks.
        self._gemini = self._model.lower().startswith("google/gemini")
        # Gemini barge-in: echo levels measured during the running answer, a small
        # ring of held-back audio (flushed on barge) and the loud-run counter.
        self._echo_levels: deque[float] = deque(maxlen=100)
        self._gemini_held: deque[str] = deque(maxlen=12)
        self._gemini_barge = False
        self._gemini_loud_run = 0
        self._gemini_last_loud = 0.0
        self._tool_name = persona.delegate_tool_name
        self._calls: dict[str, _PendingCall] = {}
        self._call_names: dict[str, str] = {}
        self._seen_calls: set[str] = set()
        # Tool names the client offered in its session.update (Kiosk Satellite's
        # local toolbox: end_conversation, Home Assistant MCP tools). They are kept
        # in the tool list and their calls are forwarded to the client, which runs
        # them and sends the function_call_output itself.
        self._client_tools: set[str] = set()
        # Every background task (delegates, deferred response.create), for teardown.
        self._jobs: set[asyncio.Task[None]] = set()
        self._last_client_type: str | None = None
        self._client_lock = asyncio.Lock()
        self._session_sent = False
        # The session runs the forced auto-responding VAD (set by the session rewrite).
        self._auto_response = False
        # Set while no response is active upstream (a response.create is only
        # accepted when none is running).
        self._idle = asyncio.Event()
        self._idle.set()
        # A response.created is expected until these monotonic times: a
        # response.create was just forwarded / the forced VAD is about to answer a
        # finished turn.
        self._request_until = 0.0
        self._vad_until = 0.0
        self._created = 0  # response.created events seen
        self._last_created_at = 0.0
        self._speech_since_created = False
        self._auto_created = False  # the running response is the VAD's own
        self._changed = asyncio.Event()  # wakes _wait_until when the above change
        self._cue_pending = False
        # A user utterance that still needs its answer: set on speech_stopped,
        # cleared when a response (VAD's or the client's cue) is created. Kiosk
        # Satellite re-asks for a turn it thinks unanswered; a cue for a turn that
        # was already answered would answer it twice.
        self._turn_open = False
        # Echo speech the client dropped (conversation.item.delete): an auto answer
        # it may still provoke is cancelled quietly (see _DROP_ECHO_WINDOW_S).
        self._suppress_auto_until = 0.0
        self._muted_response = False
        # The client is being shown a placeholder response while Hermes works.
        self._hold_open = False
        self._holds = 0
        self._levels: deque[float] = deque(maxlen=_GATE_WINDOW)
        # The upstream's own accounting (openrouter.session.cost), when it sends it.
        self.cost_usd: float | None = None
        self.upstream_ms: int | None = None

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
            tasks = [up_task, down_task, *self._jobs]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._calls.clear()

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coro, name=f"{self._label}-{name}")
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)
        return task

    # -- response bookkeeping

    def _expect_until(self) -> float:
        return max(self._request_until, self._vad_until)

    def _expecting(self) -> bool:
        return time.monotonic() < self._expect_until()

    def _busy(self) -> bool:
        """A response is running upstream or about to start."""
        return not self._idle.is_set() or self._expecting()

    async def _wait_until(self, predicate: Callable[[], bool], timeout: float) -> bool:
        """Wait for ``predicate``; it is re-checked on every state change and when
        the expectation window runs out. False when ``timeout`` passed first."""
        deadline = time.monotonic() + timeout
        while not predicate():
            now = time.monotonic()
            if now >= deadline:
                return False
            expect = self._expect_until()
            wake = min(deadline, expect) if expect > now else deadline
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), wake - now)
            except TimeoutError:
                pass
        return True

    async def _request_response(self, event: dict[str, Any] | None = None) -> None:
        # Marked before the send: nobody else may ask for a response until this one
        # shows up as response.created, is refused, or the window runs out.
        self._request_until = time.monotonic() + _CREATE_ACK_WAIT_S
        await self._send_up(event or rt.build_response_create())

    async def _respond_when_free(self, timeout: float) -> None:
        """Ask for a response once none is running (or anyway after ``timeout``)."""
        await self._wait_until(lambda: not self._busy(), timeout)
        await self._request_response()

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
        """Nothing in here may wait for upstream state: audio keeps arriving."""
        etype = event.get("type")
        if etype != "input_audio_buffer.append":
            self._last_client_type = str(etype)
        if etype in _UNSUPPORTED_CLIENT_EVENTS:
            if etype == "conversation.item.delete":
                # Kiosk Satellite drops a speech item it judged not the user (its
                # own echo while talking over an answer). Qwen ignores the delete
                # and answers the audio anyway: cancel that answer.
                if (not self._idle.is_set() and self._auto_created
                        and not self._speech_since_created):
                    # The response running now started after the speech: it is the
                    # echo's answer, not the answer the echo interrupted.
                    log.debug("%s: cancelling the auto answer to dropped (echo) speech", self._label)
                    await self._send_up(rt.build_response_cancel())
                else:
                    self._suppress_auto_until = time.monotonic() + _DROP_ECHO_WINDOW_S
            log.debug("%s: dropping unsupported client event %s", self._label, etype)
            return
        if self._gemini and etype in ("response.cancel", "conversation.item.truncate"):
            # Gemini Live answers unsupported_event to both; its own VAD interrupts on
            # new audio. Keep the relay's bookkeeping, skip the upstream event.
            if etype == "response.cancel":
                await self._cancel_calls()
                self._turn_open = True
                # The kiosk's own talk-over rule says it is the user: open the mic so
                # Gemini hears the speech and interrupts itself.
                self._gemini_barge = True
                self._gemini_last_loud = time.monotonic()
                for held in list(self._gemini_held):
                    await self._send_up({"type": "input_audio_buffer.append", "audio": held})
                self._gemini_held.clear()
            log.debug("%s: dropping client %s (Gemini Live cannot cancel/truncate)", self._label, etype)
            return
        if etype == "session.update":
            event = self._rewrite_session_update(event)
        elif etype == "response.cancel":
            if self._stale_cancel():
                log.debug("%s: dropping stale client response.cancel", self._label)
                return
            await self._cancel_calls()
            self._turn_open = True  # the client will re-ask for the cancelled answer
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
            # Plain turn cue (Kiosk Satellite's userTurn: sent after speech_stopped,
            # or after it cancelled an answer). The forced VAD answers the turn
            # itself, so the cue is redundant unless that answer does not come.
            if not self._idle.is_set():
                # Qwen refuses a second response.create with invalid_value.
                log.debug("%s: dropping response.create while a response is active", self._label)
                return
            if self._expecting():
                # The answer is about to start (speech_stopped just passed, or the
                # relay asked for one): forwarding now would be refused or answer
                # the turn twice. Decide once response.created came or did not.
                if not self._cue_pending:
                    self._cue_pending = True
                    self._spawn(self._turn_cue(event), "cue")
                return
            if not self._turn_open:
                # The VAD already answered this utterance (the client saw the
                # response.created before its speech_stopped and re-asks on
                # response.done): forwarding would answer the same turn twice.
                log.debug("%s: dropping response.create (the turn is already answered)",
                          self._label)
                return
            self._turn_open = False
            await self._request_response(event)
            return
        elif etype == "conversation.item.create":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call_output":
                # The client answered one of its own tools: its reply is the answer.
                self._turn_open = True
        if etype == "input_audio_buffer.append":
            event = self._gate_audio(event)
            if self._gemini:
                event = await self._gemini_audio(event)
        if event is not None:
            await self._send_up(event)
        if (etype == "session.update" and not self._style_seeded
                and self._persona.voice_style):
            self._style_seeded = True
            # Gemini Live takes accent cues better from conversation text than from
            # the system instructions: seed the persona's speaking style once.
            await self._send_up(rt.build_text_message(
                f"The user wants this speaking style for every reply: {self._persona.voice_style}."))

    @staticmethod
    def _pcm_level(audio_b64: Any) -> float | None:
        """RMS of a base64 16-bit PCM chunk (what a voice level meter reads)."""
        if not isinstance(audio_b64, str) or not audio_b64:
            return None
        try:
            pcm = base64.b64decode(audio_b64)
        except ValueError:
            return None
        n = len(pcm) - (len(pcm) % 2)
        if n < 2:
            return None
        samples = array.array("h")
        samples.frombytes(pcm[:n])
        if sys.byteorder != "little":
            samples.byteswap()
        return math.sqrt(sum(x * x for x in samples) / len(samples))

    def _gemini_threshold(self) -> float:
        """Loud enough to be the user: 3x the echo seen during this answer, min 1200."""
        if len(self._echo_levels) >= 10:
            med = sorted(self._echo_levels)[len(self._echo_levels) // 2]
            return max(_GEMINI_BARGE_LEVEL, med * _GEMINI_ECHO_MARGIN)
        return _GEMINI_BARGE_LEVEL

    async def _gemini_audio(self, event: dict[str, Any]) -> dict[str, Any]:
        """Gemini barge-in state machine.

        * response playing, mic closed: chunks are muted (own echo would interrupt
          her) and held back; 3 loud chunks over the echo floor open the mic (barge).
        * mic open (barge): audio passes through; the mic closes again once the level
          stayed quiet for _GEMINI_LISTEN_HOLD_S — the rest of the sentence gets
          through, then the next answer is echo-protected again.
        * no response playing: audio passes untouched.
        """
        audio = event.get("audio")
        level = self._pcm_level(audio)
        if level is None:
            return event
        if self._gemini_barge:
            if level >= self._gemini_threshold():
                self._gemini_last_loud = time.monotonic()
            elif time.monotonic() - self._gemini_last_loud > _GEMINI_LISTEN_HOLD_S:
                self._gemini_barge = False
                log.debug("%s: user paused — muting the mic again", self._label)
            return event
        if self._idle.is_set():
            return event  # no answer playing: the mic is in the user's hands
        self._echo_levels.append(level)
        if level >= self._gemini_threshold():
            self._gemini_loud_run += 1
            if self._gemini_loud_run >= _GEMINI_BARGE_CHUNKS:
                self._gemini_barge = True
                self._gemini_loud_run = 0
                self._gemini_last_loud = time.monotonic()
                log.info("%s: barge-in detected (Gemini) — opening the mic", self._label)
                for held in list(self._gemini_held):
                    await self._send_up({"type": "input_audio_buffer.append", "audio": held})
                self._gemini_held.clear()
                return event  # the current chunk goes straight through too
        else:
            self._gemini_loud_run = 0
        self._gemini_held.append(str(audio))
        try:
            n = len(base64.b64decode(str(audio)))
        except ValueError:
            return event
        return {**event, "audio": base64.b64encode(b"\x00" * n).decode()} if n else event

    def _gate_audio(self, event: dict[str, Any]) -> dict[str, Any]:
        """Send the room's noise to the provider as silence (Qwen's VAD answers noise)."""
        if not _NOISE_GATE:
            return event
        audio = event.get("audio")
        if not isinstance(audio, str) or not audio:
            return event
        try:
            pcm = base64.b64decode(audio)
        except ValueError:
            return event
        n = len(pcm) - (len(pcm) % 2)
        if n < 2:
            return event
        samples = array.array("h")
        samples.frombytes(pcm[:n])
        if sys.byteorder != "little":
            samples.byteswap()
        level = math.sqrt(sum(s * s for s in samples) / len(samples))
        self._levels.append(level)
        if len(self._levels) < _GATE_MIN_CHUNKS:
            return event  # the room is still being measured
        floor = sorted(self._levels)[len(self._levels) // 5]
        if floor >= _GATE_ABS_MIN and level < floor * _GATE_FACTOR:
            log.debug("%s: noise gate: chunk rms %.0f under floor %.0f", self._label, level, floor)
            return {**event, "audio": base64.b64encode(b"\x00" * len(pcm)).decode()}
        return event

    def _stale_cancel(self) -> bool:
        """The client's cancel raced the forced VAD and would hit the wrong response.

        Kiosk Satellite cancels "the answer still open" when speech stops. If that
        answer ended and the VAD's answer to the new turn started while the cancel
        was on its way, forwarding it would cancel the answer the user is waiting
        for, and nobody would ask again. A real barge-in always has a
        speech_started after the response began.
        """
        return (not self._idle.is_set() and self._auto_created
                and not self._speech_since_created
                and time.monotonic() - self._last_created_at < _STALE_CANCEL_S)

    async def _turn_cue(self, event: dict[str, Any]) -> None:
        try:
            seen = self._created
            await self._wait_until(lambda: self._created != seen or not self._expecting(),
                                   _CREATE_ACK_WAIT_S)
            if self._created != seen or self._busy() or not self._turn_open:
                log.debug("%s: dropping response.create (the turn is already answered)",
                          self._label)
                return
            # The VAD did not answer after all: the client's cue is the answer.
            self._turn_open = False
            await self._request_response(event)
        finally:
            self._cue_pending = False

    async def _speak(self, instructions: str) -> None:
        """Client asked for one specific spoken answer (kiosk speak()/start message)."""
        await self._send_up({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "system",
                     "content": [{"type": "input_text", "text": instructions}]},
        })
        # In the background: waiting here would stall the client's audio and cancels.
        self._spawn(self._respond_when_free(_SPEAK_IDLE_WAIT_S), "speak")

    def _rewrite_session_update(self, event: dict[str, Any]) -> dict[str, Any]:
        """Keep the persona's instructions/voice/tools; keep the client's other settings.

        The first update is completed with everything the persona needs. A later one
        (Kiosk Satellite sends a partial update to switch its turn detection) only
        has the fields it carries rewritten, so it cannot wipe the first one's
        instructions.
        """
        session = dict(event.get("session") or {})
        first = not self._session_sent
        self._session_sent = True
        if first or "instructions" in session:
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
        # invalid_value. Force the plain auto-respond VAD the web client uses —
        # also when the client turns detection off (turn_detection: null).
        if first or "turn_detection" in audio_in:
            turns = audio_in.get("turn_detection")
            turns = dict(turns) if isinstance(turns, dict) else {"type": "server_vad"}
            forced = turns.get("type") in (None, "server_vad", "semantic_vad")
            if forced:
                turns.setdefault("type", "server_vad")
                # Kiosk Satellite keeps the mic open while the answer plays and
                # relies on interrupt_response: false to ignore the answer's own
                # echo; its barge-in still arrives as its own response.cancel
                # (forwarded while a response is active). Probed: Qwen accepts
                # create_response: true with interrupt_response: false.
                turns["create_response"] = True
                turns["interrupt_response"] = False
                # Qwen's VAD ends the turn far too eagerly at the kiosk's 500 ms
                # silence window and cuts sentences mid-thought (same finding as
                # the browser pipeline). The model quirks carry the slow floor;
                # a client value above it is kept.
                quirk = rt.quirks_for(self._model).turn_detection or {}
                for key in ("silence_duration_ms", "prefix_padding_ms", "threshold"):
                    want = quirk.get(key)
                    if isinstance(want, (int, float)) and not isinstance(want, bool):
                        have = turns.get(key)
                        turns[key] = (want if not isinstance(have, (int, float))
                                      else max(have, want))
            self._auto_response = forced
            audio_in["turn_detection"] = turns
        if first or audio_in:
            audio["input"] = audio_in
        output = dict(audio.get("output") or {})
        if self._persona.voice and (first or "voice" in output):
            output["voice"] = self._persona.voice
        if first or output:
            audio["output"] = output
        if first or audio:
            session["audio"] = audio
        if "voice" in session and self._persona.voice:  # older flat session shape
            session["voice"] = self._persona.voice
        if first or "tools" in session:
            incoming = [t for t in (session.get("tools") or [])
                        if isinstance(t, dict) and t.get("name")]
            self._client_tools = {str(t["name"]) for t in incoming}
            tools = [rt.build_delegate_tool(self._tool_name)]
            tools += [t for t in incoming if t.get("name") != self._tool_name]
            if _END_CONVERSATION_TOOL["name"] not in self._client_tools:
                tools.append(_END_CONVERSATION_TOOL)
            session["tools"] = tools
            session["tool_choice"] = "auto"
        session.setdefault("type", "realtime")
        turns_logged = (session.get("audio") or {}).get("input", {}).get("turn_detection")
        log.info("%s: session.update turn_detection=%s", self._label, turns_logged)
        return {"type": "session.update", "session": session}

    async def _cancel_calls(self) -> None:
        """Client interrupted (barge-in sent response.cancel): settle pending tool calls."""
        calls, self._calls = self._calls, {}
        for call_id, pending in calls.items():
            if not pending.task.done():
                pending.task.cancel()  # still in _jobs, so run() awaits it
            if not pending.output_sent:
                pending.output_sent = True
                await self._send_up(rt.build_function_call_output(call_id, CANCELLED_OUTPUT))
        # The cancel was for the placeholder: its response.done is what lets the
        # client carry on (Kiosk Satellite waits for it before its next turn).
        await self._close_hold("cancelled")

    # -- upstream -> client

    async def _pump_upstream(self) -> None:
        async for event in self._up:
            await self._from_upstream(event)

    async def _from_upstream(self, event: dict[str, Any]) -> None:
        """Nothing in here may wait for upstream state: this is what reads it."""
        etype = event.get("type")
        if etype == "openrouter.session.cost":
            cost = event.get("cost_dollars")
            if isinstance(cost, (int, float)):
                self.cost_usd = float(cost)
            ms = event.get("duration_ms")
            if isinstance(ms, (int, float)):
                self.upstream_ms = int(ms)
            return  # OpenRouter's accounting, not an OpenAI-protocol event
        if etype in ("conversation.item.input_audio_transcription.completed",
                     "conversation.item.input_audio_transcription.done"):
            # Qwen transcribes the caller itself: this is what the model heard.
            text = str(event.get("transcript") or "").strip()
            if text:
                log.info("%s: heard: %s", self._label, text[:500])
        elif etype in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
            text = str(event.get("transcript") or "").strip()
            if text:
                log.info("%s: said: %s", self._label, text[:500])
        parsed = rt.parse_server_event(event)
        if isinstance(parsed, rt.ResponseCreated):
            now = time.monotonic()
            self._auto_created = self._auto_response and now >= self._request_until
            self._idle.clear()
            self._request_until = self._vad_until = 0.0
            self._created += 1
            self._last_created_at = now
            self._speech_since_created = False
            self._gemini_loud_run = 0
            self._echo_levels.clear()
            self._gemini_held.clear()
            self._turn_open = False  # this response is the answer
            self._hold_open = False  # a real response takes the placeholder's place
            self._changed.set()
            if self._auto_created and now <= self._suppress_auto_until:
                # Answer to speech the client already dropped as echo: cancel it and
                # keep it from the client (it must not come back to life as speech).
                self._suppress_auto_until = 0.0
                self._muted_response = True
                log.debug("%s: cancelling the auto answer to dropped (echo) speech", self._label)
                await self._send_up(rt.build_response_cancel())
                return
        elif isinstance(parsed, rt.ResponseDone):
            self._idle.set()
            self._changed.set()
            if self._muted_response:
                self._muted_response = False  # the cancelled echo answer stays hidden
            else:
                await self._send_client(event)
            if any(not call.answering for call in self._calls.values()):
                await self._open_hold()
            return
        elif isinstance(parsed, rt.SpeechStarted):
            self._speech_since_created = True
            self._suppress_auto_until = 0.0  # new speech: the echo window is over
        elif isinstance(parsed, rt.SpeechStopped):
            self._turn_open = True
            if self._auto_response:
                self._vad_until = time.monotonic() + _AUTO_RESPONSE_WAIT_S
                self._changed.set()
        elif isinstance(parsed, rt.UpstreamError):
            raw_err = event.get("error")
            err: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
            param = str(err.get("param") or "")
            if param == "response.create":
                # Refused: no response.created will follow this one.
                self._request_until = 0.0
                self._changed.set()
            # Races the forced-VAD flow creates: a client cancel/truncate that
            # arrives just after the provider already ended the response. The
            # provider answers invalid_value, which Kiosk Satellite would show
            # as a warning; the relay already handled it, so do not pass it on.
            if param in _IGNORED_ERROR_PARAMS:
                log.debug("%s: ignoring upstream error for %s: %s",
                          self._label, param, parsed.message)
                return
            if (self._gemini and err.get("code") == "invalid_item"
                    and "call_id" in parsed.message):
                # The client answered a tool call from a response Gemini already
                # interrupted: the call is gone upstream, nothing to do.
                log.debug("%s: ignoring late function_call_output: %s", self._label, parsed.message)
                return
            log.warning("%s: upstream error after client %s: %s (code=%s param=%s type=%s)",
                        self._label, self._last_client_type or "?", parsed.message,
                        err.get("code"), param or None, err.get("type"))
        elif isinstance(parsed, rt.FunctionCallStarted):
            # Some providers leave the name out of function_call_arguments.done.
            self._call_names[parsed.call_id] = parsed.name
        elif isinstance(parsed, rt.FunctionCall):
            name = parsed.name or self._call_names.get(parsed.call_id)
            if name is not None and name != self._tool_name and (
                    name in self._client_tools or name == _END_CONVERSATION_TOOL["name"]):
                # The client offered this tool itself (its local toolbox:
                # end_conversation, Home Assistant MCP tools): forward the call
                # untouched, the client runs it and sends its function_call_output.
                await self._send_client(event)
                return
            await self._on_function_call(parsed)
            return  # never forward the relay's own tool calls: it owns that loop
        if self._muted_response and not str(etype or "").startswith("input_audio_buffer."):
            return  # the cancelled echo answer's events stay hidden
        await self._send_client(event)

    async def _on_function_call(self, call: rt.FunctionCall) -> None:
        if call.call_id in self._seen_calls:
            return  # arguments.done and output_item.done both report the same call
        self._seen_calls.add(call.call_id)
        name = call.name or self._call_names.pop(call.call_id, None) or self._tool_name
        if name != self._tool_name:
            log.warning("%s: model called unknown tool %r", self._label, name)
            await self._send_up(rt.build_function_call_output(call.call_id, f"Unknown tool {name!r}."))
            # In the background: the response that made the call is still open, and
            # only this pump can read the response.done that ends it.
            self._spawn(self._respond_when_free(_TOOL_IDLE_WAIT_S), "unknown-tool")
            return
        task_text = rt.parse_delegate_arguments(call.arguments)
        task = self._spawn(self._run_delegate(call.call_id, task_text), "delegate")
        self._calls[call.call_id] = _PendingCall(task)
        if self._idle.is_set():
            await self._open_hold()  # the response.done came before the call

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
            # The response that issued the call may still be finishing, or one for
            # something the user said meanwhile is running.
            await self._wait_until(lambda: not self._busy(), _TOOL_IDLE_WAIT_S)
            pending.answering = True
            seen = self._created
            await self._request_response()
            if not await self._wait_until(lambda: self._created != seen, _CREATE_ACK_WAIT_S):
                log.warning("%s: no response to the tool output started", self._label)
            if self._calls.get(call_id) is pending:
                del self._calls[call_id]
            if not self._calls:
                # Normally a no-op: the answer's response.created replaced the
                # placeholder. If none started, end it here, or the client waits on
                # a response that never finishes.
                await self._close_hold("completed")
        finally:
            current = self._calls.get(call_id)
            if current is not None and current.task is asyncio.current_task():
                del self._calls[call_id]

    # -- tool hold

    # Kiosk Satellite ends a conversation after a few quiet seconds (10 by default)
    # unless a response is open or one of its own tools runs. It never sees the
    # relay's tool call, so a Hermes task longer than that would be hung up on.
    # Between the response.done of the response that called the tool and the
    # response.created of the one that answers it, the client is shown a response
    # of the relay's own. A client response.cancel for it cancels the Hermes call.

    def _hold_event(self, etype: str, status: str) -> dict[str, Any]:
        return {"type": etype, "response": {
            "object": "realtime.response", "id": f"resp_relay_tool_{self._holds}",
            "status": status, "output": []}}

    async def _open_hold(self) -> None:
        if self._hold_open:
            return
        self._hold_open = True
        self._holds += 1
        await self._send_client(self._hold_event("response.created", "in_progress"))

    async def _close_hold(self, status: str) -> None:
        if not self._hold_open:
            return
        self._hold_open = False
        await self._send_client(self._hold_event("response.done", status))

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
            # Both pumps and the delegate tasks send to the client.
            async with self._client_lock:
                await self._ws.send_json(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - client may already be gone
            log.debug("%s: client send failed for %s", self._label, event.get("type"))
