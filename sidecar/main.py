"""FastAPI app: static web client, ``/api/personas``, ``/healthz`` and the ``/ws`` audio bridge."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Query, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketDisconnect, WebSocketState

from . import APP_NAME, __version__
from .config import (
    ModelSelectionError, Persona, PersonaRegistry, Settings, is_model_slug, is_safe_voice,
    load_personas,
)
from .delegate import HermesDelegate
from .pipeline import Upstream, VoiceSession
from .realtime import RealtimeConnection, UpstreamConnectError, quirks_for
from .relay import RealtimeRelay
from .usage import UsageLog

log = logging.getLogger("hermes_live_voice")

UpstreamFactory = Callable[[Persona, Settings, str], Awaitable[Upstream]]

REALTIME_MODELS_TTL_S = 300.0

# Turn-based helpers (POST /api/tts, POST /api/stt for Wyoming / Assist pipelines).
DEFAULT_TTS_MODEL = "qwen/qwen-audio-3.1-tts-flash"  # voices are qwen v3.1 names (Emily_v3.1, ...)
DEFAULT_STT_MODEL = "qwen/qwen-audio-3.1-asr-flash"
TTS_MAX_CHARS = 4000
STT_MAX_BYTES = 25 * 1024 * 1024
TTS_PCM_RATE = 24000  # OpenRouter returns 16-bit little-endian mono PCM at 24 kHz


class _TTSBody(BaseModel):
    persona: str
    text: str = Field(min_length=1, max_length=TTS_MAX_CHARS)
    voice: str | None = None

_SECRET_RE = re.compile(r"(sk-or-[A-Za-z0-9_-]{4})[A-Za-z0-9_-]+|(Bearer\s+)[^\s\"',]+", re.IGNORECASE)


def redact(text: str) -> str:
    """Mask anything key-shaped. Defence in depth: the code never logs keys on purpose."""
    return _SECRET_RE.sub(lambda m: f"{m.group(1)}…[redacted]" if m.group(1) else f"{m.group(2)}[redacted]", text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # These libraries dump handshake headers / request details at DEBUG.
    for noisy in ("websockets", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # uvicorn's WebSocket layer logs every frame at DEBUG (audio hex, transcript text).
    logging.getLogger("uvicorn").setLevel(max(logging.INFO, logging.getLevelName(level)))


async def open_openrouter(persona: Persona, settings: Settings, model: str) -> Upstream:
    return await RealtimeConnection.open(
        base_url=settings.realtime_url,
        model=model,
        api_key=persona.openrouter_api_key.get_secret_value(),
    )


def normalise_realtime_models(payload: Any) -> list[dict[str, Any]]:
    """Reduce OpenRouter's realtime model list to ``[{id, name, pricing, tools_supported}]``.

    Tolerant about the envelope (``{"data": [...]}``, ``{"models": [...]}`` or a bare list)
    and about items being objects or plain slug strings. Raises ``ValueError`` if no list is found.
    """
    items = payload
    if isinstance(payload, dict):
        items = payload.get("data", payload.get("models"))
    if not isinstance(items, list):
        raise ValueError("unexpected payload shape")
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict):
            continue
        slug = item.get("id") or item.get("slug")
        if not isinstance(slug, str) or not is_model_slug(slug) or slug in seen:
            continue
        seen.add(slug)
        name = item.get("name")
        models.append({
            "id": slug,
            "name": name if isinstance(name, str) else slug,
            "pricing": item.get("pricing") if isinstance(item.get("pricing"), dict) else None,
            "tools_supported": quirks_for(slug).supports_tools,
        })
    return models


def origin_allowed(origin: str | None, host: str | None, allowed: frozenset[str]) -> bool:
    """Block cross-site WebSocket hijacking: a browser page may only connect from our own origin.

    Non-browser clients send no ``Origin`` and are allowed (they are not subject to CSWSH).
    """
    if not origin:
        return True
    origin = origin.rstrip("/").lower()
    if origin in allowed or "*" in allowed:
        return True
    return bool(host) and urlsplit(origin).netloc == host.lower()


class _BrowserSocket:
    """Adapts a Starlette WebSocket to :class:`sidecar.pipeline.Browser`."""

    def __init__(self, ws: WebSocket) -> None:
        self._ws = ws
        self._lock = asyncio.Lock()

    async def send_bytes(self, data: bytes) -> None:
        async with self._lock:
            await self._ws.send_bytes(data)

    async def send_json(self, message: dict[str, Any]) -> None:
        async with self._lock:
            await self._ws.send_json(message)

    async def receive(self) -> bytes | str | None:
        try:
            message = await self._ws.receive()
        except (WebSocketDisconnect, RuntimeError):
            return None
        if message["type"] == "websocket.disconnect":
            return None
        if message.get("bytes") is not None:
            return message["bytes"]
        return message.get("text") or ""

    async def fail(self, text: str, code: int = 1011) -> None:
        try:
            await self.send_json({"type": "error", "message": text, "fatal": True})
        except Exception:  # noqa: BLE001
            pass
        await self.close(code)

    async def close(self, code: int = 1000) -> None:
        if self._ws.application_state is WebSocketState.CONNECTED:
            try:
                await self._ws.close(code)
            except Exception:  # noqa: BLE001
                pass


def create_app(
    settings: Settings | None = None,
    *,
    registry: PersonaRegistry | None = None,
    upstream_factory: UpstreamFactory = open_openrouter,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    registry = registry if registry is not None else load_personas(settings.personas_dir)
    started = time.monotonic()
    state: dict[str, Any] = {"sessions": 0, "http": http_client,
                             "usage": UsageLog(settings.usage_log)}
    models_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        owns_client = state["http"] is None
        if owns_client:
            state["http"] = httpx.AsyncClient(follow_redirects=False)
        try:
            yield
        finally:
            if owns_client:
                await state["http"].aclose()
                state["http"] = None

    app = FastAPI(title=APP_NAME, version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({
            "status": "ok",
            "version": __version__,
            "personas": len(registry.personas),
            "personas_unavailable": len(registry.problems),
            "active_sessions": state["sessions"],
            "max_sessions": settings.max_sessions,
            "uptime_s": int(time.monotonic() - started),
        })

    @app.get("/api/personas")
    async def personas() -> JSONResponse:
        return JSONResponse(
            registry.public_list(settings.default_persona, settings.allow_adhoc_models),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/realtime-models")
    async def realtime_models(persona: str = Query(default="")) -> JSONResponse:
        """Proxy OpenRouter's realtime model list with the persona's key (never an open proxy)."""
        who = registry.get(persona)
        if who is None:
            return JSONResponse({"error": "Unknown persona."}, status_code=404)
        headers = {"Cache-Control": "no-store"}
        cached = models_cache.get(who.name)
        if cached and time.monotonic() - cached[0] < REALTIME_MODELS_TTL_S:
            return JSONResponse({"data": cached[1], "cached": True}, headers=headers)
        try:
            response = await state["http"].get(
                settings.realtime_models_url,
                headers={"Authorization": f"Bearer {who.openrouter_api_key.get_secret_value()}"},
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            log.warning("realtime model list for %s failed: %s", who.name, type(exc).__name__)
            return JSONResponse({"error": "Could not reach OpenRouter."}, status_code=502, headers=headers)
        if response.status_code != 200:
            log.warning("realtime model list for %s: HTTP %d", who.name, response.status_code)
            return JSONResponse(
                {"error": f"OpenRouter answered HTTP {response.status_code}.",
                 "upstream_status": response.status_code},
                status_code=502, headers=headers,
            )
        try:
            models = normalise_realtime_models(response.json())
        except ValueError:
            log.warning("realtime model list for %s: unexpected payload", who.name)
            return JSONResponse({"error": "OpenRouter returned an unexpected model list."},
                                status_code=502, headers=headers)
        models_cache[who.name] = (time.monotonic(), models)
        return JSONResponse({"data": models, "cached": False}, headers=headers)

    @app.get("/api/usage")
    async def usage() -> JSONResponse:
        """Aggregated usage log: per model sessions, duration, cost, $/hour."""
        return JSONResponse(state["usage"].summary(), headers={"Cache-Control": "no-store"})

    @app.post("/api/tts")
    async def tts(body: _TTSBody) -> Response:
        """Text -> speech with a persona's voice: raw 24 kHz 16-bit mono PCM.

        Feeds the Wyoming bridge (Home Assistant Assist pipelines, turn based).
        """
        who = registry.get(body.persona)
        if who is None:
            return JSONResponse({"error": "Unknown persona."}, status_code=404)
        voice = (body.voice or "").strip() or who.tts_voice or who.voice or ""
        if voice and not is_safe_voice(voice):
            return JSONResponse({"error": "Invalid voice name."}, status_code=400)
        t0 = time.monotonic()
        tts_model = who.tts_model or DEFAULT_TTS_MODEL
        payload: dict[str, Any] = {
            "model": tts_model,
            "input": body.text,
            "response_format": "pcm",
        }
        if voice:
            payload["voice"] = voice
        try:
            response = await state["http"].post(
                f"{settings.openrouter_api_base}/audio/speech",
                headers={"Authorization": f"Bearer {who.openrouter_api_key.get_secret_value()}"},
                json=payload,
                timeout=60.0,
            )
        except httpx.HTTPError as exc:
            log.warning("tts for %s failed: %s", who.name, type(exc).__name__)
            return JSONResponse({"error": "Could not reach OpenRouter."}, status_code=502)
        if response.status_code != 200:
            log.warning("tts for %s: HTTP %d", who.name, response.status_code)
            return JSONResponse(
                {"error": f"OpenRouter answered HTTP {response.status_code}.",
                 "upstream_status": response.status_code},
                status_code=502,
            )
        state["usage"].record(channel="tts", persona=who.name, model=tts_model, voice=voice,
                              chars=len(body.text), duration_s=round(time.monotonic() - t0, 2))
        return Response(content=response.content,
                        headers={"Content-Type": f"audio/pcm; rate={TTS_PCM_RATE}; channels=1"})

    @app.post("/api/stt")
    async def stt(request: Request, persona: str = Query(default="")) -> JSONResponse:
        """WAV in -> text out (OpenRouter transcription). Feeds the Wyoming bridge."""
        who = registry.get(persona)
        if who is None:
            return JSONResponse({"error": "Unknown persona."}, status_code=404)
        audio = await request.body()
        t0 = time.monotonic()
        if not audio or len(audio) > STT_MAX_BYTES:
            return JSONResponse({"error": "Expected a non-empty WAV body up to 25 MB."}, status_code=400)
        try:
            response = await state["http"].post(
                f"{settings.openrouter_api_base}/audio/transcriptions",
                headers={"Authorization": f"Bearer {who.openrouter_api_key.get_secret_value()}"},
                data={"model": who.stt_model or DEFAULT_STT_MODEL},
                files={"file": ("audio.wav", audio, "audio/wav")},
                timeout=60.0,
            )
        except httpx.HTTPError as exc:
            log.warning("stt for %s failed: %s", who.name, type(exc).__name__)
            return JSONResponse({"error": "Could not reach OpenRouter."}, status_code=502)
        if response.status_code != 200:
            log.warning("stt for %s: HTTP %d", who.name, response.status_code)
            return JSONResponse(
                {"error": f"OpenRouter answered HTTP {response.status_code}.",
                 "upstream_status": response.status_code},
                status_code=502,
            )
        try:
            text = str(response.json().get("text", ""))
        except ValueError:
            return JSONResponse({"error": "OpenRouter returned an unexpected transcript."}, status_code=502)
        state["usage"].record(channel="stt", persona=who.name,
                              model=who.stt_model or DEFAULT_STT_MODEL, bytes=len(audio),
                              duration_s=round(time.monotonic() - t0, 2))
        return JSONResponse({"text": text})

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        if not origin_allowed(ws.headers.get("origin"), ws.headers.get("host"), settings.allowed_origins):
            log.warning("rejected WebSocket from foreign origin %r", ws.headers.get("origin"))
            await ws.close(1008)  # before accept -> HTTP 403
            return
        await ws.accept()
        browser = _BrowserSocket(ws)

        name = ws.query_params.get("persona") or settings.default_persona or ""
        persona = registry.get(name)
        if persona is None:
            problem = registry.problem_for(name)
            detail = f"Persona '{name}' is unavailable: {problem.problem}" if problem else "Unknown persona."
            await browser.fail(detail, 1008)
            return
        try:
            choice = persona.select_model(
                ws.query_params.get("model"), ws.query_params.get("voice"),
                allow_adhoc=settings.allow_adhoc_models,
            )
        except ModelSelectionError as exc:
            await browser.fail(str(exc), 1008)
            return
        tools = choice.tools_supported
        # Optional per-session speaking-style hint from the web UI ("accent").
        # Voice models take accent cues from prompt text (Gemini docs); some
        # (Gemini's US conditioning, Qwen's fixed voices) may ignore it.
        accent = " ".join((ws.query_params.get("accent") or "").split())[:200]
        instructions = persona.instructions
        if accent:
            instructions += (f"\n\nSpeaking style requested by the user: {accent}. "
                             "Use this accent and register in every reply.")
        if state["sessions"] >= settings.max_sessions:
            await browser.fail(f"Too many voice sessions (max {settings.max_sessions}).", 1013)
            return

        state["sessions"] += 1
        label = f"{persona.name}#{id(ws) & 0xFFFF:04x}"
        t0 = time.monotonic()
        upstream: Upstream | None = None
        try:
            await browser.send_json(
                {"type": "state", "state": "connecting", "model": choice.slug, "tools": tools}
            )
            try:
                upstream = await upstream_factory(persona, settings, choice.slug)
            except UpstreamConnectError as exc:
                log.warning("%s: upstream connect failed: %s", label, exc)
                await browser.fail(exc.user_message())
                return
            log.info("%s: voice session started (model=%s%s)", label, choice.slug,
                     "" if choice.configured else ", ad hoc")
            if not tools:
                log.warning("%s: model %s does not support function calling; %s is disabled",
                            label, choice.slug, persona.delegate_tool_name)
            session = VoiceSession(
                upstream=upstream,
                browser=browser,
                delegate=HermesDelegate(
                    client=state["http"],
                    api_base=settings.hermes_api_base,
                    profile=persona.hermes_profile,
                    api_key=persona.hermes_api_key.get_secret_value(),
                    timeout_s=persona.delegate_timeout_s,
                ),
                model=choice.slug,
                instructions=instructions,
                voice=choice.voice,
                delegate_tool_name=persona.delegate_tool_name,
                transcription_model=persona.transcription_model,
                turn_detection=choice.turn_detection,
                accent=accent or None,
                voice_style=persona.voice_style,
                label=label,
            )
            await session.run()  # closes upstream in its own finally
            upstream = None
            state["usage"].record(channel="web", persona=persona.name, model=choice.slug,
                                  voice=choice.voice, session=label, accent=accent or None,
                                  duration_s=round(time.monotonic() - t0, 2),
                                  close_reason=session.close_reason,
                                  cost_usd=session.cost_usd, upstream_ms=session.upstream_ms)
            if session.close_reason == "upstream_closed":
                await browser.fail("The voice model closed the session.", 1011)
            log.info("%s: voice session ended (%s, %.0fs)", label, session.close_reason,
                     time.monotonic() - t0)
        except Exception:  # noqa: BLE001
            log.exception("%s: voice session crashed", label)
            await browser.fail("Internal error in the voice session.")
        finally:
            state["sessions"] -= 1
            if upstream is not None:
                await upstream.close()
            await browser.close()

    @app.websocket("/realtime")
    async def realtime_relay_endpoint(ws: WebSocket) -> None:
        """OpenAI Realtime protocol relay for one persona.

        For clients built on OpenAI's Realtime API (e.g. Kiosk Satellite's OpenAI
        provider with a custom endpoint). The persona comes from ?persona= or, when
        a client only knows a model field (?model=<something>), from that value.
        """
        # Same check as /ws: without it any website open in a LAN browser could
        # connect here and drive the agent. Native apps send no Origin and pass.
        if not origin_allowed(ws.headers.get("origin"), ws.headers.get("host"), settings.allowed_origins):
            log.warning("rejected realtime relay WebSocket from foreign origin %r",
                        ws.headers.get("origin"))
            await ws.close(1008)  # before accept -> HTTP 403
            return
        await ws.accept()
        name = (ws.query_params.get("persona") or "").strip()
        if not name:
            # ?model= names a persona only when it is one: Kiosk Satellite appends
            # its own model (&model=gpt-realtime) to an endpoint without a query.
            model = (ws.query_params.get("model") or "").strip()
            known = registry.get(model) is not None or registry.problem_for(model) is not None
            name = model if model and (known or not settings.default_persona) else (
                settings.default_persona or "")
        persona = registry.get(name)
        if persona is None:
            problem = registry.problem_for(name)
            detail = (f"Persona '{name}' is unavailable: {problem.problem}" if problem
                      else f"Unknown persona '{name}'.")
            await ws.send_json({"type": "error", "error": {"message": detail}})
            await ws.close(code=1008)
            return
        if state["sessions"] >= settings.max_sessions:
            await ws.send_json({"type": "error",
                                "error": {"message": f"Too many voice sessions (max {settings.max_sessions})."}})
            await ws.close(code=1013)
            return

        state["sessions"] += 1
        label = f"{persona.name}#relay{id(ws) & 0xFFFF:04x}"
        t0 = time.monotonic()
        upstream: Upstream | None = None
        try:
            choice = persona.default_model
            try:
                upstream = await upstream_factory(persona, settings, choice.slug)
            except UpstreamConnectError as exc:
                log.warning("%s: upstream connect failed: %s", label, exc)
                await ws.send_json({"type": "error", "error": {"message": exc.user_message()}})
                await ws.close(code=1011)
                return
            relay = RealtimeRelay(
                ws=ws,
                persona=persona,
                upstream=upstream,
                delegate=HermesDelegate(
                    client=state["http"],
                    api_base=settings.hermes_api_base,
                    profile=persona.hermes_profile,
                    api_key=persona.hermes_api_key.get_secret_value(),
                    timeout_s=persona.delegate_timeout_s,
                ),
                label=label,
                model=choice.slug,
            )
            log.info("%s: realtime relay started (model=%s)", label, choice.slug)
            reason = await relay.run()
            upstream = None
            state["usage"].record(channel="relay", persona=persona.name, model=choice.slug,
                                  voice=persona.voice, session=label,
                                  duration_s=round(time.monotonic() - t0, 2),
                                  close_reason=reason, cost_usd=relay.cost_usd,
                                  upstream_ms=relay.upstream_ms)
            log.info("%s: realtime relay ended (%s, %.0fs)", label, reason,
                     time.monotonic() - t0)
        except Exception:  # noqa: BLE001
            log.exception("%s: realtime relay crashed", label)
        finally:
            state["sessions"] -= 1
            if upstream is not None:
                await upstream.close()
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    @app.middleware("http")
    async def no_store_client_files(request: Request, call_next):
        # The UI's JS changes with releases; a cached app.js hides new controls.
        response = await call_next(request)
        if request.url.path in ("/", "/index.html", "/app.js", "/worklet.js"):
            response.headers["Cache-Control"] = "no-store"
        return response

    if settings.client_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.client_dir, html=True), name="client")
    else:
        log.warning("client directory %s not found; web UI disabled", settings.client_dir)
    return app


def main() -> None:
    import uvicorn

    settings = Settings.from_env()
    configure_logging(settings.log_level)
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_config=None,
        access_log=False,
        ws_max_size=1024 * 1024,
        ws_ping_interval=20,
        ws_ping_timeout=20,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
