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

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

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


class PersonaFile(BaseModel):
    """Schema of a persona YAML file. Unknown keys are rejected to catch typos."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str
    display_name: str | None = None
    voice_model: str
    voice: str | None = None
    instructions: str = Field(min_length=1)
    hermes_profile: str
    delegate_tool_name: str = "ask_hermes"
    delegate_timeout_s: float = Field(default=300.0, gt=0, le=3600)
    # Optional: enables user-speech transcripts (`audio.input.transcription.model`).
    transcription_model: str | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("must be a lowercase id matching [a-z][a-z0-9_-]* (max 48 chars)")
        return v

    @field_validator("voice_model")
    @classmethod
    def _check_model(cls, v: str) -> str:
        if not _MODEL_RE.match(v) or "/" not in v:
            raise ValueError("must be an OpenRouter model slug like 'vendor/model'")
        return v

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
class Persona:
    """A fully resolved, usable persona (config + secrets)."""

    name: str
    display_name: str
    voice_model: str
    voice: str | None
    instructions: str
    hermes_profile: str
    delegate_tool_name: str
    delegate_timeout_s: float
    transcription_model: str | None
    openrouter_api_key: SecretStr = field(repr=False)
    hermes_api_key: SecretStr = field(repr=False)

    @property
    def tools_supported(self) -> bool:
        return quirks_for(self.voice_model).supports_tools

    def public(self) -> dict[str, Any]:
        """Browser-safe description. Never contains secrets or instructions."""
        return {
            "name": self.name,
            "display_name": self.display_name,
            "voice_model": self.voice_model,
            "delegate_tool": self.delegate_tool_name if self.tools_supported else None,
            "available": True,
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

    def public_list(self, default: str | None = None) -> list[dict[str, Any]]:
        items = [p.public() for p in self.personas.values()]
        items += [p.public() for p in self.problems]
        for item in items:
            item["default"] = bool(default) and item["name"] == default and item["available"]
        return items


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(x) for x in err["loc"]) or "(file)"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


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
    return Persona(
        name=spec.name,
        display_name=spec.display_name or spec.name.replace("_", " ").replace("-", " ").title(),
        voice_model=spec.voice_model,
        voice=spec.voice,
        instructions=spec.instructions,
        hermes_profile=spec.hermes_profile,
        delegate_tool_name=spec.delegate_tool_name,
        delegate_timeout_s=spec.delegate_timeout_s,
        transcription_model=spec.transcription_model,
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
                PersonaProblem(spec.name, path.name, str(exc), spec.display_name, spec.voice_model)
            )
            continue
        if not persona.tools_supported:
            log.warning(
                "persona %s: model %s does not support function calling; %s is disabled",
                persona.name, persona.voice_model, persona.delegate_tool_name,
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
    log_level: str = "INFO"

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
            log_level=level,
        )
