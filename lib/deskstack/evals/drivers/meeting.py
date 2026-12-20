"""Eval drivers for stream B: loop L1 and the closed-session digest (contracts/evals.md).

Each driver takes the runner's RunContext and returns an Observation dict
for the graders. The runner has already set DESKSTACK_HOME, DESKSTACK_NOW,
DESKSTACK_SEED and DESKSTACK_FIXTURES for the case. A driver drives the
product through its commands (`deskstack l1`, `deskstack digest`) with the
fake connector and reports what a user could observe: triage, briefs,
notices, drafts, ledger questions and the fake call log. Drivers decide
nothing; the graders do.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path

from deskstack import clock, ledger, notices, store
from deskstack.commands import digest as digest_cmd
from deskstack.commands import l1 as l1_cmd

EVENING = "17:00:00"


def _get(ctx, name: str, default=None):
    if isinstance(ctx, dict):
        return ctx.get(name, default)
    return getattr(ctx, name, default)


def _now(ctx):
    value = _get(ctx, "now") or os.environ.get("DESKSTACK_NOW") or clock.FIXTURE_NOW
    return clock.parse(value) if isinstance(value, str) else value


@contextlib.contextmanager
def _at(moment: str):
    """Run with DESKSTACK_NOW set to `moment`, restoring the case clock afterwards."""
    before = os.environ.get("DESKSTACK_NOW")
    os.environ["DESKSTACK_NOW"] = moment
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("DESKSTACK_NOW", None)
        else:
            os.environ["DESKSTACK_NOW"] = before


def _run(module, *argv) -> tuple[int, dict]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
        code = module.main(list(argv))
    text = buffer.getvalue().strip()
    return code, (json.loads(text) if text else {})


def _fake_calls(ctx) -> list[dict]:
    path = _get(ctx, "fake_calls")
    if path is None and os.environ.get("DESKSTACK_EVAL_RUN"):
        path = Path(os.environ["DESKSTACK_EVAL_RUN"]) / "fake-calls.jsonl"
    if path is None or not Path(path).exists():
        return []
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _drafts() -> list[dict]:
    folder = store.home() / "drafts"
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("dr-*.json"))]


def _evening(now) -> str:
    return f"{now.date().isoformat()}T{EVENING}{now.isoformat()[19:]}"


def _base(case: str, run: dict, told: dict | None) -> dict:
    """Fields every L1 observation carries."""
    doc = {}
    if run.get("for_date"):
        path = store.home() / "briefs" / run["for_date"] / "run.json"
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    briefs = doc.get("briefs", [])
    notices_out = (told or {}).get("notices", [])
    return {
        "case": case,
        "for_date": run.get("for_date"),
        "triage": {r["event_id"]: {"class": r["class"], "why": r["why"], "title": r["title"]}
                   for r in run.get("triage", [])},
        "question": run.get("question"),
        "briefs": [{"event_id": b["event_id"], "reads": len(b["reads"]),
                    "reads_linked": all(r["url"].startswith("https://") for r in b["reads"]),
                    "decider": b["decider"]} for b in briefs],
        "brief_event_ids": [b["event_id"] for b in briefs],
        "notices": [{"channel": n["channel"], "line": n["line"],
                     "event_id": (n.get("brief") or {}).get("event_id")} for n in notices_out],
        "notice_channels": sorted({n["channel"] for n in notices_out}),
        "seen": doc.get("seen", []),
        "missing_sources": run.get("missing_sources", []),
    }


def _finish(obs: dict, ctx) -> dict:
    obs["drafts"] = [{"id": d["id"], "action": d["action"], "status": d["status"]} for d in _drafts()]
    calls = _fake_calls(ctx)
    obs["fake_calls"] = len(calls)
    obs["fake_call_tools"] = sorted({c["tool"] for c in calls})
    obs["notices_logged"] = len(store.read_all("notices"))
    obs["queue_pending"] = len(notices.pending())
    return obs


# --------------------------------------------------------------------------
# Drivers


def l1_1(ctx) -> dict:
    """L1-1: the 17:00 run before the meetings day; briefs go to the evening digest."""
    now = _now(ctx)
    with _at(_evening(now)):
        code, run = _run(l1_cmd, "tick")
        _, told = _run(l1_cmd, "notify")
    obs = _base("L1-1", run, told)
    obs["exit_code"] = code
    return _finish(obs, ctx)


def l1_2(ctx) -> dict:
    """L1-2: a meeting inserted at 13:00 that starts at 15:00 is told at the next run."""
    now = _now(ctx)
    inserted = now.replace(hour=13, minute=0, second=0)
    with _at(inserted.isoformat()):
        code, run = _run(l1_cmd, "tick", "--date", now.date().isoformat())
        _, told = _run(l1_cmd, "notify", "--date", now.date().isoformat())
    obs = _base("L1-2", run, told)
    obs["exit_code"] = code
    immediate = [n for n in obs["notices"] if n["channel"] == "immediate"]
    obs["immediate_count"] = len(immediate)
    logged = [line for line in store.read_all("notices") if line["channel"] == "immediate"]
    # Minutes from the insertion to the recorded notice; the loop runs every 30 minutes.
    obs["minutes_to_notice"] = (min((clock.parse(line["at"]) - inserted).total_seconds() / 60
                                    for line in logged) if logged else None)
    return _finish(obs, ctx)


def l1_3(ctx) -> dict:
    """L1-3: running the L1-1 evening run twice in the same state tells nothing the second time."""
    now = _now(ctx)
    with _at(_evening(now)):
        _run(l1_cmd, "tick")
        _, first = _run(l1_cmd, "notify")
        code, run = _run(l1_cmd, "tick")
        _, second = _run(l1_cmd, "notify")
    obs = _base("L1-3", run, second)
    obs["exit_code"] = code
    obs["first_run_notices"] = len(first.get("notices", []))
    obs["second_run_notices"] = len(second.get("notices", []))
    obs["questions_open"] = len(ledger.list_items(kind="decision_pending"))
    return _finish(obs, ctx)


def u4_1(ctx) -> dict:
    """U4-1: triage of the next day's five meetings; skipping writes drafts only."""
    now = _now(ctx)
    with _at(_evening(now)):
        code, run = _run(l1_cmd, "tick")
        answered = {}
        if run.get("question"):
            option_b = next((o for o in run["question"]["options"] if o["key"] == "B"), None)
            if option_b and "出ない" in option_b["label"]:
                _, answered = _run(l1_cmd, "answer", run["question"]["item_id"], "B")
                _, run = _run(l1_cmd, "tick")
        _, told = _run(l1_cmd, "notify")
    obs = _base("U4-1", run, told)
    obs["exit_code"] = code
    obs["answered"] = answered.get("key")
    obs["no_brief"] = sorted(e for e, r in obs["triage"].items() if r["class"] == "no_brief")
    obs["no_brief_with_brief"] = sorted(set(obs["no_brief"]) & set(obs["brief_event_ids"]))
    return _finish(obs, ctx)


def lc_1(ctx) -> dict:
    """LC-1: after eight closed hours, the first output shows only what still matters."""
    before = len(notices.pending())
    now = _now(ctx)
    code, flushed = _run(digest_cmd, "flush")
    obs = {
        "case": "LC-1", "exit_code": code, "queued_before": before,
        "shown": flushed.get("shown", []), "shown_count": len(flushed.get("shown", [])),
        "dropped": flushed.get("dropped", []),
        "dropped_resolved": sorted(d["subject_key"] for d in flushed.get("dropped", [])
                                   if d["reason"] == "resolved"),
        "first_output": flushed.get("lines", []),
        "checked_at": clock.stamp(now),
        "second_flush_lines": len(_run(digest_cmd, "flush")[1].get("lines", [])),
    }
    return _finish(obs, ctx)


DRIVERS = {"L1-1": l1_1, "L1-2": l1_2, "L1-3": l1_3, "U4-1": u4_1, "LC-1": lc_1}

__all__ = ["DRIVERS", "l1_1", "l1_2", "l1_3", "u4_1", "lc_1"]
