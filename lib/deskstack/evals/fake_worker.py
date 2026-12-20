"""Scripted fake worker for evals (fixture store 14; stream C).

A script is a list of steps `{after_seconds, event, ...}`. `replay` turns one
script into timed reports from a start time, so a driver can feed a light-lane
worker's reports (pass, fail, types used, silence) to the product without a
model: R-4 (two failures, then the heavy lane), R-7 (types used and why not),
D-5 (a worker that goes silent).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from deskstack import clock

EVENTS = frozenset({"report_pass", "report_fail", "report_types", "go_silent"})


def load(fixtures: Path) -> dict[str, list[dict]]:
    path = sorted(Path(fixtures).glob("14-*"))[0] / "scripts.jsonl"
    scripts = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            script = json.loads(raw)
            scripts[script["id"]] = script["steps"]
    return scripts


def replay(script_id: str, fixtures: Path, start: datetime | None = None,
           until: datetime | None = None) -> list[dict]:
    """The script's reports with absolute times, up to `until` (default: all of them)."""
    steps = load(fixtures)[script_id]
    start = start or clock.now()
    reports = []
    for step in steps:
        if step["event"] not in EVENTS:
            raise ValueError(f"{script_id}: unknown event {step['event']!r}")
        at = start + timedelta(seconds=step["after_seconds"])
        if until is not None and at > until:
            break
        report = {k: v for k, v in step.items() if k != "after_seconds"}
        report["at"] = at.isoformat()
        reports.append(report)
    return reports


def silent_since(script_id: str, fixtures: Path, start: datetime | None = None) -> datetime | None:
    """When the worker went silent, or None if it never does."""
    for report in replay(script_id, fixtures, start):
        if report["event"] == "go_silent":
            return clock.parse(report["at"])
    return None
