"""Per-connection orchestration: browser WS ⇄ OpenRouter realtime WS ⇄ Hermes delegate.

:class:`TurnState` holds the (pure, synchronous) barge-in decision logic.
:class:`VoiceSession` wires the three parties together using small structural
interfaces so it can be driven by fakes in tests.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import realtime as rt
from .delegate import DelegateResult

log = logging.getLogger(__name__)

MAX_AUDIO_FRAME_BYTES = 256 * 1024  # ~5 s of PCM16@24k; anything larger is not a mic frame
CANCELLED_OUTPUT = "Cancelled: the user interrupted before the agent finished. Do not retry unless asked."
_RESPONSE_IDLE_WAIT_S = 10.0


class Upstream(Protocol):
    async def send(self, event: rt.Event) -> None: ...
    def __aiter__(self) -> AsyncIterator[rt.Event]: ...
    async def close(self) -> None: ...


class Browser(Protocol):
    async def send_bytes(self, data: bytes) -> None: ...
    async def send_json(self, message: dict[str, Any]) -> None: ...
    async def receive(self) -> bytes | str | None:
        """Next frame from the browser: bytes (audio), str (JSON) or None when closed."""
        ...


class Delegate(Protocol):
    async def ask(self, task: str) -> DelegateResult: ...


# ----------------------------------------------------------------- barge-in logic


@dataclass(frozen=True)
class BargeIn:
    """What to do when server VAD reports that the user started speaking."""

    cancel_response: bool  # send response.cancel upstream
    clear_output: bool  # send output_audio_buffer.clear upstream


@dataclass
class TurnState:
    """Tracks the model's current response and decides what audio may reach the browser."""

    quirks: rt.ModelQuirks = field(default_factory=rt.ModelQuirks)
    response_active: bool = False
    response_id: str | None = None
    muted: bool = False
    _cancelled: set[str] = field(default_factory=set)

    def response_created(self, response_id: str | None) -> None:
        self.response_active = True
        self.response_id = response_id
        self.muted = False  # a new response is, by definition, not the interrupted one

    def response_done(self, response_id: str | None) -> None:
        if response_id:
            self._cancelled.discard(response_id)
        if response_id is None or self.response_id is None or response_id == self.response_id:
            self.response_active = False
            self.response_id = None

    def speech_started(self) -> BargeIn:
        """User barged in. Mutes the interrupted response; returns upstream actions.

        The browser is *always* told to stop playback (it may still be playing audio
        from an already-finished response). Upstream cancel/clear are only useful —
        and only sent — while a response is in progress.
        """
        active = self.response_active
        if active:
            self.muted = True
            if self.response_id:
                if len(self._cancelled) > 64:
                    self._cancelled.clear()
                self._cancelled.add(self.response_id)
        return BargeIn(cancel_response=active and self.quirks.supports_cancel, clear_output=active)

    def is_cancelled(self, response_id: str | None) -> bool:
        return bool(response_id) and response_id in self._cancelled

    def allow_audio(self, response_id: str | None) -> bool:
        """False for late deltas of an interrupted response."""
        if self.is_cancelled(response_id):
            return False
        return not self.muted


# ---------------------------------------------------------------------- session


@dataclass
class _PendingCall:
    task: asyncio.Task[None]
    output_sent: bool = False


class VoiceSession:
    def __init__(
        self,
        *,
        upstream: Upstream,
        browser: Browser,
        delegate: Delegate,
        model: str,
        instructions: str,
        voice: str | None,
        delegate_tool_name: str = "ask_hermes",
        transcription_model: str | None = None,
        turn_detection: dict[str, Any] | None = None,
        accent: str | None = None,
        voice_style: str | None = None,
        label: str = "session",
    ) -> None:
        self._up = upstream
        self._browser = browser
        self._delegate = delegate
        self._quirks = rt.quirks_for(model)
        self._instructions = instructions
        self._voice = voice
        self._tool_name = delegate_tool_name
        self._transcription_model = transcription_model
        self._turn_detection = turn_detection
        self._accent = accent
        self._voice_style = voice_style
        self._label = label

        self.turn = TurnState(self._quirks)
        self._idle = asyncio.Event()
        self._idle.set()
        self._calls: dict[str, _PendingCall] = {}
        self._seen_calls: set[str] = set()
        self._call_names: dict[str, str] = {}
        self._expected_errors: set[str] = set()
        self._ids = itertools.count(1)
        self.close_reason: str = "closed"
        # The upstream's own accounting (openrouter.session.cost), when it sends it.
        self.cost_usd: float | None = None
        self.upstream_ms: int | None = None

    # -- lifecycle

    def session_update(self) -> rt.Event:
        tools = [rt.build_delegate_tool(self._tool_name)] if self._quirks.supports_tools else None
        td = self._turn_detection if self._turn_detection is not None else self._quirks.turn_detection
        return rt.build_session_update(
            instructions=self._instructions,
            voice=self._voice,
            tools=tools,
            transcription_model=self._transcription_model,
            turn_detection=td,
        )

    async def run(self) -> None:
        """Bridge until either side closes. Always closes the upstream socket."""
        up_task: asyncio.Task[None] | None = None
        down_task: asyncio.Task[None] | None = None
        try:
            await self._up.send(self.session_update())
            style = self._accent or self._voice_style
            if style:
                # System instructions alone often don't move the accent; conversation
                # text does (the same way an ask_hermes round-trip used to prime it).
                await self._up.send(rt.build_text_message(
                    f"The user wants this speaking style for every reply: {style}."))
            up_task = asyncio.create_task(self._pump_upstream(), name=f"{self._label}-up")
            down_task = asyncio.create_task(self._pump_browser(), name=f"{self._label}-down")
            done, _ = await asyncio.wait({up_task, down_task}, return_when=asyncio.FIRST_COMPLETED)
            if up_task in done:
                self.close_reason = "upstream_closed"
            else:
                self.close_reason = "client_closed"
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    log.warning("%s: pump failed: %r", self._label, task.exception())
        finally:
            # Close upstream FIRST: this is what stops billing.
            await self._up.close()
            pending = [t for t in (up_task, down_task) if t is not None]
            pending += [c.task for c in self._calls.values()]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._calls.clear()

    async def _pump_browser(self) -> None:
        while True:
            frame = await self._browser.receive()
            if frame is None:
                return
            if isinstance(frame, bytes):
                await self.handle_browser_audio(frame)
            # Text frames from the browser are reserved (keep-alives); ignored for now.

    async def _pump_upstream(self) -> None:
        async for event in self._up:
            await self.handle_upstream_event(event)

    # -- browser -> upstream

    async def handle_browser_audio(self, pcm: bytes) -> None:
        if not pcm or len(pcm) > MAX_AUDIO_FRAME_BYTES:
            return
        if len(pcm) % 2:
            pcm = pcm[:-1]  # PCM16 frames are an even number of bytes
        await self._up.send(rt.build_audio_append(pcm))

    # -- upstream -> browser

    async def handle_upstream_event(self, raw: rt.Event) -> None:
        if raw.get("type") == "openrouter.session.cost":
            cost = raw.get("cost_dollars")
            if isinstance(cost, (int, float)):
                self.cost_usd = float(cost)
            ms = raw.get("duration_ms")
            if isinstance(ms, (int, float)):
                self.upstream_ms = int(ms)
            return  # OpenRouter's accounting, not a protocol event for the browser
        event = rt.parse_server_event(raw)
        match event:
            case rt.AudioDelta(pcm=pcm, response_id=rid):
                if pcm and self.turn.allow_audio(rid):
                    await self._browser.send_bytes(pcm)
            case rt.SpeechStarted():
                await self._barge_in()
            case rt.SpeechStopped():
                await self._browser.send_json({"type": "speech_stopped"})
            case rt.Transcript(role=role, text=text, final=final, response_id=rid):
                if role == "assistant" and not self.turn.allow_audio(rid):
                    return
                if text or final:
                    await self._browser.send_json(
                        {"type": "transcript", "role": role, "text": text, "final": final}
                    )
            case rt.ResponseCreated(response_id=rid):
                self.turn.response_created(rid)
                self._idle.clear()
                await self._browser.send_json({"type": "state", "state": "responding"})
            case rt.ResponseDone(response_id=rid, status=status):
                self.turn.response_done(rid)
                if not self.turn.response_active:
                    self._idle.set()
                await self._browser.send_json(
                    {"type": "state", "state": "working" if self._calls else "listening",
                     "response_status": status}
                )
            case rt.FunctionCallStarted(call_id=call_id, name=name):
                self._call_names[call_id] = name
            case rt.FunctionCall():
                await self._on_function_call(event)
            case rt.SessionReady():
                await self._browser.send_json({"type": "state", "state": "ready"})
            case rt.UpstreamError(message=message, code=code, event_id=event_id):
                await self._on_upstream_error(message, code, event_id)
            case _:
                pass

    async def _barge_in(self) -> None:
        plan = self.turn.speech_started()
        # 1. Browser first: stopping playback is the latency-critical part.
        await self._browser.send_json({"type": "speech_started"})
        # 2. Abort any in-flight delegate HTTP request and settle its function call.
        for call_id, call in list(self._calls.items()):
            call.task.cancel()
            if not call.output_sent:
                call.output_sent = True
                await self._send_quietly(rt.build_function_call_output(call_id, CANCELLED_OUTPUT))
                await self._browser.send_json(
                    {"type": "tool_call", "name": self._tool_name, "status": "cancelled"}
                )
        self._calls.clear()
        # 3. Tell the model to stop. Both are best-effort: some models reject them.
        if plan.cancel_response:
            await self._send_quietly(rt.build_response_cancel(self._expect_error("cancel")))
        if plan.clear_output:
            await self._send_quietly(rt.build_output_audio_clear(self._expect_error("clear")))

    def _expect_error(self, kind: str) -> str:
        event_id = f"hv_{kind}_{next(self._ids)}"
        if len(self._expected_errors) > 64:
            self._expected_errors.clear()
        self._expected_errors.add(event_id)
        return event_id

    async def _on_upstream_error(self, message: str, code: str | None, event_id: str | None) -> None:
        lowered = f"{code or ''} {message}".lower()
        benign = (
            (event_id is not None and event_id in self._expected_errors)
            or "cancel" in lowered
            or "output_audio_buffer" in lowered
            or "active response" in lowered
        )
        if benign:
            # e.g. "no active response" / "response.cancel not supported": expected, non-fatal.
            log.debug("%s: ignoring upstream error (%s): %s", self._label, code, message)
            return
        log.warning("%s: upstream error (%s): %s", self._label, code, message)
        await self._browser.send_json({"type": "error", "message": message, "fatal": False})

    async def _send_quietly(self, event: rt.Event) -> None:
        try:
            await self._up.send(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - upstream may already be gone
            log.debug("%s: upstream send failed for %s", self._label, event.get("type"))

    # -- delegate

    async def _on_function_call(self, call: rt.FunctionCall) -> None:
        if call.call_id in self._seen_calls:
            return  # same call reported by both arguments.done and output_item.done
        self._seen_calls.add(call.call_id)
        name = call.name or self._call_names.pop(call.call_id, None) or self._tool_name
        if self.turn.is_cancelled(call.response_id):
            await self._send_quietly(rt.build_function_call_output(call.call_id, CANCELLED_OUTPUT))
            return
        if name != self._tool_name:
            log.warning("%s: model called unknown tool %r", self._label, name)
            await self._send_quietly(
                rt.build_function_call_output(call.call_id, f"Unknown tool {name!r}.")
            )
            await self._send_quietly(rt.build_response_create())
            return
        task_text = rt.parse_delegate_arguments(call.arguments)
        # Notify the browser before starting, so "started" always precedes "done".
        await self._browser.send_json({"type": "tool_call", "name": name, "status": "started"})
        await self._browser.send_json({"type": "state", "state": "working"})
        task = asyncio.create_task(
            self._run_delegate(call.call_id, task_text), name=f"{self._label}-delegate"
        )
        self._calls[call.call_id] = _PendingCall(task)

    async def _run_delegate(self, call_id: str, task_text: str) -> None:
        try:
            try:
                result = await self._delegate.ask(task_text)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a delegate bug must not kill the voice session
                log.exception("%s: delegate crashed", self._label)
                result = DelegateResult("I couldn't reach the agent just now.", False)

            pending = self._calls.get(call_id)
            if pending is None or pending.output_sent:
                return  # barge-in already settled this call
            pending.output_sent = True
            await self._send_quietly(rt.build_function_call_output(call_id, result.text))
            # The response that issued the call may still be finishing; a second
            # response.create while one is active is rejected by the API.
            try:
                await asyncio.wait_for(self._idle.wait(), _RESPONSE_IDLE_WAIT_S)
            except TimeoutError:
                pass
            await self._send_quietly(rt.build_response_create())
            try:
                await self._browser.send_json(
                    {"type": "tool_call", "name": self._tool_name,
                     "status": "done" if result.ok else "failed"}
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - browser already gone; run() is tearing down
                pass
        finally:
            current = self._calls.get(call_id)
            if current is not None and current.task is asyncio.current_task():
                del self._calls[call_id]
