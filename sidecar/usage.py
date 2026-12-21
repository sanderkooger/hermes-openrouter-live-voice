"""Per-session usage log: durations + the upstream's reported cost.

Every voice session (and every TTS/STT call) appends one JSON line to
``USAGE_LOG`` (default ``data/usage.jsonl``). Each line carries the model, the
wall-clock duration, and — when the provider sends one — the OpenRouter
``openrouter.session.cost`` event's ``cost_dollars`` / ``duration_ms``. That is
enough to recompute a model's real $/hour later: ``GET /api/usage`` aggregates
the file (per channel + model): sessions, duration, cost, cost per hour, and the
most recent entries.

The log is a plain append-only file so it survives container restarts (mount a
volume on ``/app/data``) and can be copied off for analysis.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("hermes_live_voice")

_RECENT = 30


class UsageLog:
    """Append-only JSONL usage log with a small aggregation over it."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path | None:
        return self._path

    def record(self, **entry: Any) -> None:
        """Append one usage row. Never raises: accounting must not break a session."""
        if self._path is None:
            return
        row = {"ts": round(time.time(), 3), **entry}
        line = json.dumps(row, sort_keys=True, default=str)
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError as exc:  # read-only mount, bad path: warn once per write
                log.warning("usage log write failed (%s): %s", self._path, exc)

    def entries(self) -> list[dict[str, Any]]:
        if self._path is None or not self._path.exists():
            return []
        with self._lock:
            try:
                text = self._path.read_text(encoding="utf-8")
            except OSError:
                return []
        rows: list[dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue  # a torn line from a crash: skip it
            if isinstance(obj, dict):
                rows.append(obj)
        return rows

    def summary(self) -> dict[str, Any]:
        """Aggregate the log per (channel, model) for the /api/usage endpoint."""
        rows = self.entries()
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            channel = str(row.get("channel") or "")
            model = str(row.get("model") or "")
            g = groups.setdefault((channel, model), {
                "channel": channel, "model": model, "sessions": 0, "duration_s": 0.0,
                "cost_usd": 0.0, "cost_rows": 0, "chars": 0, "last_ts": None,
            })
            g["sessions"] += 1
            try:
                g["duration_s"] += float(row.get("duration_s") or 0)
            except (TypeError, ValueError):
                pass
            cost = row.get("cost_usd")
            if isinstance(cost, (int, float)):
                g["cost_usd"] += float(cost)
                g["cost_rows"] += 1
            try:
                g["chars"] += int(row.get("chars") or 0)
            except (TypeError, ValueError):
                pass
            ts = row.get("ts")
            if isinstance(ts, (int, float)):
                g["last_ts"] = ts if g["last_ts"] is None else max(g["last_ts"], ts)

        out: list[dict[str, Any]] = []
        for g in groups.values():
            dur = g["duration_s"]
            g["duration_s"] = round(dur, 1)
            g["cost_usd"] = round(g["cost_usd"], 6)
            # $/hour only makes sense for live sessions with a known cost.
            if g["channel"] in ("web", "relay") and dur > 0 and g["cost_rows"]:
                g["cost_per_hour_usd"] = round(g["cost_usd"] / (dur / 3600.0), 2)
            else:
                g["cost_per_hour_usd"] = None
            out.append(g)

        # Live sessions first, cheapest $/hour first; then TTS/STT rows by model.
        out.sort(key=lambda g: (
            g["channel"] not in ("web", "relay"),
            g["cost_per_hour_usd"] is None,
            g["cost_per_hour_usd"] or 0.0,
            g["model"],
        ))
        return {
            "log": str(self._path) if self._path else None,
            "rows": len(rows),
            "groups": out,
            "recent": rows[-_RECENT:],
        }
