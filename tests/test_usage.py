"""The usage log: per-session durations and upstream cost aggregation."""

from __future__ import annotations

import json
from pathlib import Path

from sidecar.usage import UsageLog


def test_usage_summary_groups_by_channel_and_model(tmp_path: Path) -> None:
    log = UsageLog(tmp_path / "usage.jsonl")
    log.record(channel="web", persona="anna", model="qwen/qwen-audio-3.1-realtime-flash",
               duration_s=60.0, cost_usd=0.001, close_reason="client_closed")
    log.record(channel="web", persona="anna", model="qwen/qwen-audio-3.1-realtime-flash",
               duration_s=300.0, cost_usd=0.005, close_reason="client_closed")
    log.record(channel="relay", persona="anna", model="fish-audio/realtime-1-mini",
               duration_s=120.0, cost_usd=0.04, close_reason="client_closed")
    log.record(channel="tts", persona="anna", model="qwen/qwen-audio-3.1-tts-flash",
               chars=42, duration_s=1.5)
    (tmp_path / "usage.jsonl").open("a").write("not json at all\n")

    summary = log.summary()
    assert summary["rows"] == 4
    groups = {(g["channel"], g["model"]): g for g in summary["groups"]}
    qwen = groups[("web", "qwen/qwen-audio-3.1-realtime-flash")]
    assert qwen["sessions"] == 2 and qwen["duration_s"] == 360.0
    assert qwen["cost_usd"] == 0.006
    assert qwen["cost_per_hour_usd"] == 0.06  # 0.006 over 0.1 h
    fish = groups[("relay", "fish-audio/realtime-1-mini")]
    assert fish["cost_per_hour_usd"] == 1.2  # 0.04 over 2 min
    tts = groups[("tts", "qwen/qwen-audio-3.1-tts-flash")]
    assert tts["chars"] == 42 and tts["cost_per_hour_usd"] is None
    # Live sessions sorted cheapest $/hour first, TTS last.
    assert summary["groups"][0]["model"].endswith("realtime-flash")
    assert summary["groups"][-1]["channel"] == "tts"


def test_usage_log_disabled_and_missing_cost(tmp_path: Path) -> None:
    assert UsageLog(None).summary()["rows"] == 0
    log = UsageLog(tmp_path / "u.jsonl")
    log.record(channel="web", persona="anna", model="m", duration_s=10.0)  # no cost reported
    group = log.summary()["groups"][0]
    assert group["cost_usd"] == 0.0 and group["cost_per_hour_usd"] is None
    assert json.loads((tmp_path / "u.jsonl").read_text().splitlines()[0])["model"] == "m"
