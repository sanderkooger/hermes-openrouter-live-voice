"""Settings and persona loading.

Personas are YAML files (one per persona) in ``PERSONAS_DIR``. Secrets are *never*
stored in those files: they are resolved from the environment by persona name and
kept in :class:`pydantic.SecretStr` so they cannot leak through ``repr``/logging.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator,
)

from .realtime import quirks_for

log = logging.getLogger(__name__)

DEFAULT_PORT = 8787
DEFAULT_PERSONAS_DIR = "./personas"
DEFAULT_HERMES_API_BASE = "http://host.docker.internal:8642"
DEFAULT_REALTIME_URL = "wss://openrouter.ai/api/alpha/realtime"
DEFAULT_MAX_SESSIONS = 5  # OpenRouter allows 5 concurrent realtime sessions per account

_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_model_slug(value: str) -> bool:
    """True for something shaped like an OpenRouter slug (``vendor/model``)."""
    return bool(_MODEL_RE.match(value)) and "/" in value


def is_safe_voice(value: str) -> bool:
    return bool(_VOICE_RE.match(value))


_TURN_DETECTION_KEYS = frozenset({
    "type", "threshold", "prefix_padding_ms", "silence_duration_ms",
    "create_response", "interrupt_response", "eagerness",
})


def validate_turn_detection(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate an ``audio.input.turn_detection`` override from a persona YAML."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("must be a mapping like {type: server_vad, silence_duration_ms: 1200}")
    unknown = sorted(set(value) - _TURN_DETECTION_KEYS)
    if unknown:
        raise ValueError(
            f"unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(_TURN_DETECTION_KEYS))}"
        )
    if value.get("type") not in ("server_vad", "semantic_vad"):
        raise ValueError("type must be 'server_vad' or 'semantic_vad'")
    return dict(value)


class ConfigError(ValueError):
    """Invalid global configuration (bad env var). Fatal at startup."""


def env_suffix(name: str) -> str:
    """``my-bot`` -> ``MY_BOT`` (the suffix used for per-persona env keys)."""
    return name.upper().replace("-", "_")


def _usable_secret(value: str | None) -> str | None:
    """Return the stripped secret, or ``None`` if unset or an obvious placeholder."""
    if value is None:
        return None
    value = value.strip()
    if not value or value.startswith("<") or value.endswith("..."):
        return None
    return value


class ModelEntry(BaseModel):
    """One switchable voice model of a persona (an item of ``models:``)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    slug: str
    label: str | None = None
    voice: str | None = None  # overrides the persona-level voice for this model
    voices: list[str] | None = None  # optional: other voice names to offer in the UI
    voice_labels: dict[str, str] | None = None  # optional: labels shown in the UI voice list
    notes: str | None = None
    turn_detection: dict[str, Any] | None = None  # overrides the persona-level setting

    @field_validator("slug")
    @classmethod
    def _check_slug(cls, v: str) -> str:
        if not is_model_slug(v):
            raise ValueError("must be an OpenRouter model slug like 'vendor/model'")
        return v

    @field_validator("turn_detection")
    @classmethod
    def _check_turn_detection(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_turn_detection(v)


class PersonaFile(BaseModel):
    """Schema of a persona YAML file. Unknown keys are rejected to catch typos."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str
    display_name: str | None = None
    voice_model: str | None = None  # required unless `models` is given
    voice: str | None = None
    models: list[ModelEntry] | None = None
    instructions: str = Field(min_length=1)
    hermes_profile: str
    delegate_tool_name: str = "ask_hermes"
    delegate_timeout_s: float = Field(default=300.0, gt=0, le=3600)
    # Optional: enables user-speech transcripts (`audio.input.transcription.model`).
    transcription_model: str | None = None
    # Optional: TTS model for POST /api/tts (default qwen/qwen-audio-3.1-tts-flash).
    tts_model: str | None = None
    # Optional: TTS voice for POST /api/tts (None -> the persona's live voice).
    tts_voice: str | None = None
    # Optional: short speaking-style line seeded as conversation text in live
    # sessions (accent/register — Gemini Live follows conversation text more than
    # system instructions).
    voice_style: str | None = None
    # Optional: STT model for POST /api/stt (default qwen/qwen-audio-3.1-asr-flash).
    stt_model: str | None = None
    # Optional `audio.input.turn_detection` override for every model of this persona
    # (e.g. {type: server_vad, silence_duration_ms: 1200}); per-model entries may override.
    turn_detection: dict[str, Any] | None = None

    @field_validator("turn_detection")
    @classmethod
    def _check_turn_detection(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_turn_detection(v)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("must be a lowercase id matching [a-z][a-z0-9_-]* (max 48 chars)")
        return v

    @field_validator("voice_model")
    @classmethod
    def _check_model(cls, v: str | None) -> str | None:
        if v is not None and not is_model_slug(v):
            raise ValueError("must be an OpenRouter model slug like 'vendor/model'")
        return v

    @field_validator("tts_model", "stt_model")
    @classmethod
    def _check_audio_model(cls, v: str | None) -> str | None:
        if v is not None and not is_model_slug(v):
            raise ValueError("must be an OpenRouter model slug like 'vendor/model'")
        return v

    @model_validator(mode="after")
    def _check_models(self) -> PersonaFile:
        if self.models is None:
            if not self.voice_model:
                raise ValueError("voice_model: required (or give a `models` list)")
            return self
        if not self.models:
            raise ValueError("models: must contain at least one entry")
        slugs = [m.slug for m in self.models]
        dupes = sorted({s for s in slugs if slugs.count(s) > 1})
        if dupes:
            raise ValueError(f"models: duplicate slug {dupes[0]!r}")
        if self.voice_model and self.voice_model not in slugs:
            raise ValueError("voice_model: must be one of the slugs listed in `models`")
        return self

    @field_validator("hermes_profile")
    @classmethod
    def _check_profile(cls, v: str) -> str:
        if not _PROFILE_RE.match(v):
            raise ValueError("must be a Hermes profile name ([A-Za-z0-9._-])")
        return v

    @field_validator("delegate_tool_name")
    @classmethod
    def _check_tool(cls, v: str) -> str:
        if not _TOOL_RE.match(v):
            raise ValueError("must be a valid function name ([A-Za-z0-9_-])")
        return v


@dataclass(frozen=True)
class ModelChoice:
    """A resolved voice model + voice, either configured on a persona or ad hoc."""

    slug: str
    label: str
    voice: str | None
    voices: tuple[str, ...] = ()
    notes: str | None = None
    default: bool = False
    configured: bool = True
    turn_detection: dict[str, Any] | None = None
    voice_labels: dict[str, str] | None = None

    @property
    def tools_supported(self) -> bool:
        return quirks_for(self.slug).supports_tools

    def public(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "label": self.label,
            "voice": self.voice,
            "voices": list(self.voices),
            "voice_labels": dict(self.voice_labels or {}),
            "notes": self.notes,
            "default": self.default,
            "tools_supported": self.tools_supported,
        }


class ModelSelectionError(ValueError):
    """The requested model may not be used with this persona. The message is user-facing."""


@dataclass(frozen=True)
class Persona:
    """A fully resolved, usable persona (config + secrets)."""

    name: str
    display_name: str
    voice_model: str  # the default model's slug
    voice: str | None  # the default model's voice
    instructions: str
    hermes_profile: str
    delegate_tool_name: str
    delegate_timeout_s: float
    transcription_model: str | None
    openrouter_api_key: SecretStr = field(repr=False)
    hermes_api_key: SecretStr = field(repr=False)
    models: tuple[ModelChoice, ...] = ()  # always >= 1 entry for a loaded persona
    tts_model: str | None = None  # POST /api/tts; None -> DEFAULT_TTS_MODEL
    tts_voice: str | None = None  # POST /api/tts; None -> the persona's live voice
    stt_model: str | None = None  # POST /api/stt; None -> DEFAULT_STT_MODEL
    voice_style: str | None = None  # seeded as a conversation message in live sessions

    def __post_init__(self) -> None:
        if not self.models:  # personas built without an explicit list get the single default
            object.__setattr__(
                self, "models",
                (ModelChoice(self.voice_model, self.voice_model, self.voice, default=True),),
            )

    @property
    def tools_supported(self) -> bool:
        return quirks_for(self.voice_model).supports_tools

    @property
    def default_model(self) -> ModelChoice:
        return next((m for m in self.models if m.default), self.models[0])

    def select_model(
        self, model: str | None, voice: str | None = None, *, allow_adhoc: bool = False
    ) -> ModelChoice:
        """Pick the model for one voice session (``/ws?model=...&voice=...``).

        * no ``model`` -> the persona default;
        * a configured slug -> that entry;
        * anything else -> only with ``allow_adhoc`` and a well-formed slug.

        An explicit ``voice`` wins if it looks like a voice name; otherwise the entry's
        own voice is used. Ad-hoc models never inherit a configured voice, because voice
        names are model specific (no voice = the model's default voice).
        """
        model = (model or "").strip()
        voice = (voice or "").strip()
        explicit_voice = voice if voice and is_safe_voice(voice) else None
        if not model:
            choice = self.default_model
        else:
            choice = next((m for m in self.models if m.slug == model), None)
        if choice is not None:
            if explicit_voice and explicit_voice != choice.voice:
                return ModelChoice(choice.slug, choice.label, explicit_voice, choice.voices,
                                   choice.notes, choice.default,
                                   turn_detection=choice.turn_detection,
                                   voice_labels=choice.voice_labels)
            return choice
        shown = model if is_model_slug(model) else "(invalid slug)"
        if not allow_adhoc:
            raise ModelSelectionError(f"Model {shown} is not configured for persona {self.name}.")
        if not is_model_slug(model):
            raise ModelSelectionError("Invalid model slug (expected 'vendor/model').")
        return ModelChoice(model, model, explicit_voice, configured=False)

    def public(self) -> dict[str, Any]:
        """Browser-safe description. Never contains secrets or instructions."""
        return {
            "name": self.name,
            "display_name": self.display_name,
            "voice_model": self.voice_model,
            "delegate_tool": self.delegate_tool_name if self.tools_supported else None,
            "available": True,
            "models": [m.public() for m in self.models],
        }


@dataclass(frozen=True)
class PersonaProblem:
    """A persona file that could not be turned into a usable persona."""

    name: str  # persona name if known, else the file stem
    source: str  # file name (not a full path)
    problem: str  # human readable, never contains secret values
    display_name: str | None = None
    voice_model: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name or self.name,
            "voice_model": self.voice_model,
            "delegate_tool": None,
            "available": False,
            "models": [],
            "problem": self.problem,
        }


@dataclass
class PersonaRegistry:
    personas: dict[str, Persona] = field(default_factory=dict)
    problems: list[PersonaProblem] = field(default_factory=list)

    def get(self, name: str) -> Persona | None:
        return self.personas.get(name)

    def problem_for(self, name: str) -> PersonaProblem | None:
        return next((p for p in self.problems if p.name == name), None)

    def public_list(self, default: str | None = None, allow_adhoc: bool = False) -> list[dict[str, Any]]:
        items = [p.public() for p in self.personas.values()]
        items += [p.public() for p in self.problems]
        for item in items:
            item["default"] = bool(default) and item["name"] == default and item["available"]
            item["allow_adhoc"] = allow_adhoc and item["available"]
        return items


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(x) for x in err["loc"]) or "(file)"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def resolve_models(spec: PersonaFile) -> tuple[ModelChoice, ...]:
    """Turn ``voice_model``/``voice``/``models`` into the ordered list of choices.

    Without ``models`` there is exactly one choice. With ``models`` the default is the
    entry matching ``voice_model`` if given, else the first; an entry's ``voice``
    (or the first of its ``voices``) overrides the persona-level ``voice``.
    """
    if spec.models is None:
        assert spec.voice_model is not None  # guaranteed by PersonaFile validation
        return (ModelChoice(spec.voice_model, spec.voice_model, spec.voice, default=True,
                            turn_detection=spec.turn_detection),)
    default_slug = spec.voice_model or spec.models[0].slug
    choices = []
    for entry in spec.models:
        voices = tuple(v for v in (entry.voices or []) if v)
        voice = entry.voice or (voices[0] if voices else None) or spec.voice
        if entry.voice and entry.voice not in voices and voices:
            voices = (entry.voice, *voices)
        td = entry.turn_detection if entry.turn_detection is not None else spec.turn_detection
        choices.append(ModelChoice(entry.slug, entry.label or entry.slug, voice, voices,
                                   entry.notes, default=entry.slug == default_slug,
                                   turn_detection=td, voice_labels=entry.voice_labels))
    return tuple(choices)


def resolve_persona(spec: PersonaFile, env: Mapping[str, str]) -> Persona:
    """Attach secrets from ``env``. Raises :class:`ValueError` naming the missing variable."""
    suffix = env_suffix(spec.name)
    or_key = _usable_secret(env.get(f"OPENROUTER_API_KEY_{suffix}")) or _usable_secret(
        env.get("OPENROUTER_API_KEY")
    )
    if not or_key:
        raise ValueError(
            f"OPENROUTER_API_KEY_{suffix} (or the OPENROUTER_API_KEY fallback) is not set"
        )
    hermes_key = _usable_secret(env.get(f"HERMES_API_KEY_{suffix}"))
    if not hermes_key:
        raise ValueError(f"HERMES_API_KEY_{suffix} is not set")
    models = resolve_models(spec)
    default = next(m for m in models if m.default)
    return Persona(
        name=spec.name,
        display_name=spec.display_name or spec.name.replace("_", " ").replace("-", " ").title(),
        voice_model=default.slug,
        voice=default.voice,
        models=models,
        instructions=spec.instructions,
        hermes_profile=spec.hermes_profile,
        delegate_tool_name=spec.delegate_tool_name,
        delegate_timeout_s=spec.delegate_timeout_s,
        transcription_model=spec.transcription_model,
        tts_model=spec.tts_model,
        tts_voice=spec.tts_voice,
        voice_style=spec.voice_style,
        stt_model=spec.stt_model,
        openrouter_api_key=SecretStr(or_key),
        hermes_api_key=SecretStr(hermes_key),
    )


def load_personas(directory: str | Path, env: Mapping[str, str] | None = None) -> PersonaRegistry:
    """Load every ``*.yaml`` / ``*.yml`` file in ``directory``.

    A broken persona never takes the service down: it is recorded as a
    :class:`PersonaProblem` (shown greyed-out in the UI with the reason).
    """
    env = os.environ if env is None else env
    registry = PersonaRegistry()
    root = Path(directory)
    if not root.is_dir():
        log.warning("personas directory %s does not exist", root)
        return registry

    files = sorted(p for p in root.iterdir() if p.is_file() and p.suffix in (".yaml", ".yml"))
    for path in files:
        stem = path.stem
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            registry.problems.append(PersonaProblem(stem, path.name, f"cannot read YAML: {exc}"))
            continue
        if not isinstance(raw, dict):
            registry.problems.append(PersonaProblem(stem, path.name, "file must be a YAML mapping"))
            continue
        try:
            spec = PersonaFile.model_validate(raw)
        except ValidationError as exc:
            registry.problems.append(
                PersonaProblem(stem, path.name, f"invalid persona: {_format_validation_error(exc)}")
            )
            continue
        if spec.name in registry.personas or registry.problem_for(spec.name):
            registry.problems.append(
                PersonaProblem(
                    f"{spec.name} ({path.name})", path.name, f"duplicate persona name '{spec.name}'"
                )
            )
            continue
        try:
            persona = resolve_persona(spec, env)
        except ValueError as exc:
            registry.problems.append(
                PersonaProblem(spec.name, path.name, str(exc), spec.display_name,
                               resolve_models(spec)[0].slug if not spec.voice_model else spec.voice_model)
            )
            continue
        for choice in persona.models:
            if not choice.tools_supported:
                log.warning(
                    "persona %s: model %s does not support function calling; %s is disabled with it",
                    persona.name, choice.slug, persona.delegate_tool_name,
                )
        registry.personas[persona.name] = persona

    for problem in registry.problems:
        log.warning("persona %s (%s) unavailable: %s", problem.name, problem.source, problem.problem)
    log.info("loaded %d persona(s), %d unavailable", len(registry.personas), len(registry.problems))
    return registry


def _int_env(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc
    if not lo <= value <= hi:
        raise ConfigError(f"{key} must be between {lo} and {hi}")
    return value


def _url_env(env: Mapping[str, str], key: str, default: str, schemes: tuple[str, ...]) -> str:
    value = (env.get(key) or "").strip() or default
    if not value.startswith(tuple(f"{s}://" for s in schemes)):
        raise ConfigError(f"{key} must start with one of: " + ", ".join(f"{s}://" for s in schemes))
    return value.rstrip("/")


@dataclass(frozen=True)
class Settings:
    port: int = DEFAULT_PORT
    host: str = "0.0.0.0"
    personas_dir: Path = Path(DEFAULT_PERSONAS_DIR)
    client_dir: Path = Path(__file__).resolve().parent.parent / "client"
    hermes_api_base: str = DEFAULT_HERMES_API_BASE
    realtime_url: str = DEFAULT_REALTIME_URL
    default_persona: str | None = None
    max_sessions: int = DEFAULT_MAX_SESSIONS
    allowed_origins: frozenset[str] = frozenset()
    allow_adhoc_models: bool = False
    log_level: str = "INFO"
    # JSONL usage log (durations + upstream-reported cost). None disables it.
    usage_log: Path | None = None

    @property
    def realtime_models_url(self) -> str:
        """HTTPS URL of OpenRouter's realtime model list, derived from ``realtime_url``."""
        parts = urlsplit(self.realtime_url)
        scheme = "https" if parts.scheme == "wss" else "http"
        return f"{scheme}://{parts.netloc}/api/alpha/realtime/models"

    @property
    def openrouter_api_base(self) -> str:
        """OpenRouter's v1 API base (audio speech/transcriptions), derived from ``realtime_url``."""
        parts = urlsplit(self.realtime_url)
        scheme = "https" if parts.scheme == "wss" else "http"
        return f"{scheme}://{parts.netloc}/api/v1"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        origins = frozenset(
            o.strip().rstrip("/").lower()
            for o in (env.get("ALLOWED_ORIGINS") or "").split(",")
            if o.strip()
        )
        level = (env.get("LOG_LEVEL") or "INFO").strip().upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        client_dir = (env.get("CLIENT_DIR") or "").strip()
        return cls(
            port=_int_env(env, "PORT", DEFAULT_PORT, 1, 65535),
            host=(env.get("HOST") or "0.0.0.0").strip(),
            personas_dir=Path((env.get("PERSONAS_DIR") or DEFAULT_PERSONAS_DIR).strip()),
            client_dir=Path(client_dir) if client_dir else cls.client_dir,
            hermes_api_base=_url_env(env, "HERMES_API_BASE", DEFAULT_HERMES_API_BASE, ("http", "https")),
            realtime_url=_url_env(env, "OPENROUTER_REALTIME_URL", DEFAULT_REALTIME_URL, ("wss", "ws")),
            default_persona=(env.get("DEFAULT_PERSONA") or "").strip() or None,
            max_sessions=_int_env(env, "MAX_SESSIONS", DEFAULT_MAX_SESSIONS, 1, 1000),
            allowed_origins=origins,
            allow_adhoc_models=(env.get("ALLOW_ADHOC_MODELS") or "").strip().lower() in _TRUTHY,
            log_level=level,
            usage_log=(None if (env.get("USAGE_LOG") or "").strip().lower() in ("off", "none", "0")
                       else Path((env.get("USAGE_LOG") or "data/usage.jsonl").strip())),
        )
