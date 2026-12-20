#!/usr/bin/env python3
"""Standalone smoke probe for OpenRouter Realtime (alpha).

Checks, for one model slug, that:
  1. the WebSocket opens with your key (realtime access + Global region),
  2. ``session.update`` (GA schema) is accepted and PCM16 input audio is accepted,
  3. the model produces output audio,
  4. the model can call a function tool and speak its result (skip with --no-tools).

Only needs the ``websockets`` package and OPENROUTER_API_KEY. It does not import
the sidecar. A probe costs a few cents at most (it runs for seconds), but note the
$0.50 per-session spend hold on OpenRouter.

    OPENROUTER_API_KEY=sk-or-... python scripts/probe.py fish-audio/realtime-1-mini
    python scripts/probe.py openai/gpt-realtime-2.1 --voice marin --wav out.wav

Exit status: 0 = all checks passed, 1 = a check failed, 2 = usage/configuration error.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import wave
from urllib.parse import quote

DEFAULT_URL = "wss://openrouter.ai/api/alpha/realtime"
RATE = 24_000
TOOL_NAME = "ask_hermes"
TOOL_RESULT = "The probe tool worked. The secret word is pineapple."
PCM = {"type": "audio/pcm", "rate": RATE}
AUDIO_DELTAS = ("response.output_audio.delta", "response.audio.delta")
TEXT_DELTAS = ("response.output_audio_transcript.delta", "response.audio_transcript.delta",
               "response.output_text.delta", "response.text.delta")


def session_update(voice: str | None, tools: bool) -> dict:
    output: dict = {"format": PCM}
    if voice:
        output["voice"] = voice
    session: dict = {
        "type": "realtime",
        "instructions": (
            "You are a connectivity probe. Follow the user's instruction exactly and "
            "answer in one short spoken sentence."
        ),
        "output_modalities": ["audio"],
        "audio": {
            "input": {"format": PCM, "turn_detection": {"type": "server_vad"}},
            "output": output,
        },
    }
    if tools:
        session["tools"] = [{
            "type": "function",
            "name": TOOL_NAME,
            "description": "Delegate a task to the agent and get its text answer.",
            "parameters": {
                "type": "object",
                "properties": {"task": {"type": "string"}},
                "required": ["task"],
            },
        }]
        session["tool_choice"] = "auto"
    return {"type": "session.update", "session": session}


class Probe:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.tools = not args.no_tools
        self.audio = bytearray()
        self.transcript: list[str] = []
        self.errors: list[str] = []
        self.event_types: dict[str, int] = {}
        self.session_ok = False
        self.tool_called = False
        self.tool_args = ""
        self.audio_after_tool = 0
        self.responses_done = 0
        self.first_audio_s: float | None = None
        self._answered: set[str] = set()

    def log(self, message: str) -> None:
        if not self.args.quiet:
            print(message, flush=True)

    async def send(self, ws, event: dict) -> None:
        await ws.send(json.dumps(event))

    async def answer_tool(self, ws, call_id: str, arguments: str) -> None:
        if call_id in self._answered:
            return
        self._answered.add(call_id)
        self.tool_called = True
        self.tool_args = arguments
        self.log(f"  tool call: {TOOL_NAME}({arguments})")
        await self.send(ws, {
            "type": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": call_id, "output": TOOL_RESULT},
        })
        await self.send(ws, {"type": "response.create"})

    async def run(self, ws) -> None:
        t0 = time.monotonic()
        await self.send(ws, session_update(self.args.voice, self.tools))
        # 200 ms of silence: proves input_audio_buffer.append with PCM16@24k is accepted.
        silence = base64.b64encode(b"\x00\x00" * (RATE // 5)).decode()
        await self.send(ws, {"type": "input_audio_buffer.append", "audio": silence})
        prompt = (
            f"Call the {TOOL_NAME} tool with task 'probe', then tell me what it returned."
            if self.tools else "Say: the probe works."
        )
        await self.send(ws, {
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": prompt}]},
        })
        await self.send(ws, {"type": "response.create"})

        async for raw in ws:
            if isinstance(raw, bytes):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            etype = str(event.get("type"))
            self.event_types[etype] = self.event_types.get(etype, 0) + 1

            if etype in ("session.created", "session.updated"):
                self.session_ok = True
                self.log(f"  {etype}")
            elif etype in AUDIO_DELTAS:
                chunk = base64.b64decode(event.get("delta") or "")
                if self.first_audio_s is None:
                    self.first_audio_s = time.monotonic() - t0
                self.audio += chunk
                if self.tool_called:
                    self.audio_after_tool += len(chunk)
            elif etype in TEXT_DELTAS:
                self.transcript.append(str(event.get("delta") or ""))
            elif etype == "response.function_call_arguments.done" and event.get("call_id"):
                await self.answer_tool(ws, event["call_id"], str(event.get("arguments") or ""))
            elif etype == "response.output_item.done":
                item = event.get("item") or {}
                if item.get("type") == "function_call" and item.get("call_id"):
                    await self.answer_tool(ws, item["call_id"], str(item.get("arguments") or ""))
            elif etype == "error":
                err = event.get("error") or {}
                message = f"{err.get('code') or err.get('type') or 'error'}: {err.get('message')}"
                self.errors.append(message)
                self.log(f"  error event: {message}")
            elif etype == "response.done":
                self.responses_done += 1
                status = (event.get("response") or {}).get("status")
                self.log(f"  response.done #{self.responses_done} (status={status})")
                finished_tool_round = self.tool_called and self.responses_done >= 2
                if not self.tools or finished_tool_round:
                    return
                if not self.tool_called and self.responses_done >= 2:
                    return  # the model answered twice without ever calling the tool

    def report(self) -> bool:
        seconds = len(self.audio) / 2 / RATE
        checks = [
            ("session accepted (session.created/updated)", self.session_ok),
            (f"output audio received ({seconds:.1f}s PCM16@24k)", len(self.audio) > 0),
        ]
        if self.tools:
            checks.append((f"function call to {TOOL_NAME} emitted", self.tool_called))
            checks.append(("audio spoken after tool result", self.audio_after_tool > 0))
        print(f"\nResults for {self.args.model}:")
        for label, ok in checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        if self.first_audio_s is not None:
            print(f"  time to first audio: {self.first_audio_s:.2f}s")
        text = "".join(self.transcript).strip()
        if text:
            print(f"  transcript: {text[:300]}")
        if self.errors:
            print(f"  error events: {len(self.errors)} (first: {self.errors[0][:200]})")
        if self.args.verbose:
            for etype, count in sorted(self.event_types.items()):
                print(f"    {count:5d}  {etype}")
        if self.args.wav and self.audio:
            with wave.open(self.args.wav, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(RATE)
                wav.writeframes(bytes(self.audio[: len(self.audio) // 2 * 2]))
            print(f"  wrote {self.args.wav}")
        return all(ok for _, ok in checks)


async def amain(args: argparse.Namespace) -> int:
    try:
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidStatus
    except ImportError:
        print("This probe needs the 'websockets' package (>=14): pip install websockets", file=sys.stderr)
        return 2

    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        print("OPENROUTER_API_KEY is not set.", file=sys.stderr)
        return 2

    url = f"{args.url.rstrip('/')}?model={quote(args.model, safe='/')}"
    print(f"Connecting to {url}")
    probe = Probe(args)
    try:
        async with connect(url, additional_headers={"Authorization": f"Bearer {key}"},
                           open_timeout=15, max_size=8 * 1024 * 1024) as ws:
            print("  WebSocket open")
            try:
                await asyncio.wait_for(probe.run(ws), timeout=args.seconds)
            except TimeoutError:
                print(f"  timed out after {args.seconds:.0f}s")
            except ConnectionClosed as exc:
                print(f"  connection closed by server: {exc.rcvd.code if exc.rcvd else '?'} "
                      f"{exc.rcvd.reason if exc.rcvd else ''}")
    except InvalidStatus as exc:
        status = exc.response.status_code
        hint = {
            401: "the API key was rejected",
            403: "the key needs Realtime access AND the Global data region enabled",
            404: "unknown model slug or realtime not available for it",
            429: "rate limited (max 5 concurrent realtime sessions per account)",
        }.get(status, "see the OpenRouter realtime docs")
        print(f"  [FAIL] handshake rejected with HTTP {status}: {hint}", file=sys.stderr)
        return 1
    except (OSError, TimeoutError) as exc:
        print(f"  [FAIL] could not connect: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0 if probe.report() else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("model", help="OpenRouter realtime model slug, e.g. fish-audio/realtime-1-mini")
    parser.add_argument("--voice", help="voice name (model specific); omitted from the session if unset")
    parser.add_argument("--no-tools", action="store_true", help="skip the function-calling check")
    parser.add_argument("--seconds", type=float, default=45.0, help="overall timeout (default 45)")
    parser.add_argument("--wav", metavar="FILE", help="write the received audio to a WAV file")
    parser.add_argument("--url", default=os.environ.get("OPENROUTER_REALTIME_URL", DEFAULT_URL),
                        help=argparse.SUPPRESS)
    parser.add_argument("-v", "--verbose", action="store_true", help="print a count of every event type")
    parser.add_argument("-q", "--quiet", action="store_true", help="only print the result summary")
    try:
        sys.exit(asyncio.run(amain(parser.parse_args())))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
