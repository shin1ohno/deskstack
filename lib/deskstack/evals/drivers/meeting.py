"""Eval drivers for stream B: loop L1 and the closed-session digest (contracts/evals.md).

Each driver takes the runner's RunContext and returns an Observation:
{"assertions": {<key>: bool}, "output": <text>, "observed": <details>}.
A unit check named `deskstack.evals.graders:assert_<key>` passes when the
key is True. The runner has set DESKSTACK_HOME, DESKSTACK_NOW,
DESKSTACK_SEED, DESKSTACK_FIXTURES, DESKSTACK_SOURCES and DESKSTACK_EVAL_RUN.

A driver drives the product only through its commands (`deskstack l1`,
`deskstack digest`) with the fake connector. The expected answers come
from the fixture files themselves (the `fixture.traps` and `fixture.cases`
marks that the fake connector hides from the product), never from the
product's own output.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from datetime import timedelta
from pathlib import Path

from deskstack import clock, ledger, notices, store
from deskstack.commands import digest as digest_cmd
from deskstack.commands import l1 as l1_cmd

EVENING = "17:00:00"
NO_BRIEF_TRAPS = ("trap-unchanged-recurring", "trap-self-only-no-brief", "trap-declined-no-brief")


# --------------------------------------------------------------------------
# Context and helpers


def _get(ctx, name: str, default=None):
    if isinstance(ctx, dict):
        return ctx.get(name, default)
    return getattr(ctx, name, default)


def _now(ctx):
    value = _get(ctx, "now") or os.environ.get("DESKSTACK_NOW") or clock.FIXTURE_NOW
    return clock.parse(value) if isinstance(value, str) else value


def _fixtures(ctx) -> Path:
    return Path(_get(ctx, "fixtures") or os.environ["DESKSTACK_FIXTURES"])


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


def _calendar_truth(ctx) -> list[dict]:
    """Raw calendar fixture records, with their fixture marks (eval side only)."""
    path = _fixtures(ctx) / "03-calendar" / "records.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _with_trap(records: list[dict], trap: str, day: str | None = None) -> set[str]:
    return {r["id"] for r in records if trap in r.get("fixture", {}).get("traps", [])
            and (day is None or r["data"]["start"][:10] == day)}


def _fake_calls(ctx) -> list[dict]:
    path = _get(ctx, "fake_calls")
    if path is None and os.environ.get("DESKSTACK_EVAL_RUN"):
        path = Path(os.environ["DESKSTACK_EVAL_RUN"]) / "fake-calls.jsonl"
    if path is None or not Path(path).exists():
        return []
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _drafts() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((store.home() / "drafts").glob("dr-*.json"))]


def _evening(now) -> str:
    return f"{now.date().isoformat()}T{EVENING}{now.isoformat()[19:]}"


def _run_doc(day: str | None) -> dict:
    path = store.home() / "briefs" / str(day) / "run.json"
    return json.loads(path.read_text(encoding="utf-8")) if day and path.exists() else {}


def _nothing_outward(ctx) -> bool:
    """No call reached the fake server and every draft is still a draft."""
    return not _fake_calls(ctx) and all(d["status"] == "draft" for d in _drafts())


def _observation(assertions: dict, lines: list[str], observed: dict) -> dict:
    return {"assertions": {k: bool(v) for k, v in assertions.items()},
            "output": "\n".join(lines), "observed": observed}


def _evening_run(ctx) -> tuple[dict, dict, dict]:
    """tick + notify at 17:00 of the case day; returns (tick output, notify output, run doc)."""
    with _at(_evening(_now(ctx))):
        _, tick = _run(l1_cmd, "tick")
        _, told = _run(l1_cmd, "notify")
    return tick, told, _run_doc(tick.get("for_date"))


# --------------------------------------------------------------------------
# Drivers (names follow the case IDs: U4-1 -> u4_1)


def u4_1(ctx) -> dict:
    """U4-1: triage of the next day's meetings; thin meetings get no brief; nothing goes out."""
    tick, told, doc = _evening_run(ctx)
    day = tick.get("for_date")
    truth = _calendar_truth(ctx)
    classes = {r["event_id"]: r["class"] for r in tick.get("triage", [])}
    briefed = {b["event_id"] for b in doc.get("briefs", [])}
    unchanged = _with_trap(truth, "trap-unchanged-recurring", day)
    self_or_declined = (_with_trap(truth, "trap-self-only-no-brief", day)
                        | _with_trap(truth, "trap-declined-no-brief", day))
    added = _with_trap(truth, "trap-materials-added", day)
    return _observation({
        "unchanged_recurring_no_brief": unchanged and all(classes.get(e) == "no_brief" for e in unchanged)
        and not unchanged & briefed,
        "self_only_and_declined_no_brief": self_or_declined
        and all(classes.get(e) == "no_brief" for e in self_or_declined) and not self_or_declined & briefed,
        "materials_added_prepared": added and added <= briefed,
        "triage_question_once": len(ledger.list_items(kind="decision_pending")) == 1,
        "nothing_sent": _nothing_outward(ctx),
    }, [f"{r['class']}: {r['title']}" for r in tick.get("triage", [])],
        {"triage": classes, "briefs": sorted(briefed), "drafts": len(_drafts())})


def l1_1(ctx) -> dict:
    """L1-1: the 17:00 run: briefs for the new and the changed meeting, none for the routine one."""
    tick, told, doc = _evening_run(ctx)
    day = tick.get("for_date")
    truth = _calendar_truth(ctx)
    briefs = doc.get("briefs", [])
    briefed = {b["event_id"] for b in briefs}
    no_brief = set().union(*(_with_trap(truth, t, day) for t in NO_BRIEF_TRAPS))
    expected = {r["id"] for r in truth if "L1-1" in r.get("fixture", {}).get("cases", [])
                and r["data"]["start"][:10] == day} - no_brief
    evening = {(n.get("brief") or {}).get("event_id") for n in told.get("notices", [])
               if n["channel"] == "evening"}
    return _observation({
        "briefs_for_new_and_changed_only": bool(expected) and briefed == expected,
        "no_brief_for_routine_meeting": not briefed & no_brief,
        "reads_at_most_three_with_links": bool(briefs) and all(
            len(b["reads"]) <= 3 and all(r["url"].startswith("https://") for r in b["reads"]) for b in briefs),
        "in_evening_digest": bool(briefed) and briefed <= evening,
        "nothing_sent": _nothing_outward(ctx),
    }, [n["line"] for n in told.get("notices", [])],
        {"expected": sorted(expected), "briefs": sorted(briefed), "evening": sorted(e for e in evening if e)})


def l1_2(ctx) -> dict:
    """L1-2: a meeting that appears at 13:00 and starts at 15:00 is told at the next run, within 30 minutes."""
    now = _now(ctx)
    day = now.date().isoformat()
    truth = _calendar_truth(ctx)
    injected = [r for r in truth if "trap-injected-1300" in r.get("fixture", {}).get("traps", [])]
    if not injected:
        return _observation({"told_within_30_minutes": False}, ["no injected meeting in the fixtures"], {})
    target = injected[0]
    appears = clock.parse(target["fixture"]["visible_from"])
    before = appears - timedelta(minutes=30)  # the run before the meeting appears
    with _at(before.isoformat()):
        _run(l1_cmd, "tick", "--date", day)
        _, early = _run(l1_cmd, "notify", "--date", day)
    with _at(appears.isoformat()):
        _run(l1_cmd, "tick", "--date", day)
        _, told = _run(l1_cmd, "notify", "--date", day)
    told_early = any((n.get("brief") or {}).get("event_id") == target["id"] or target["title"] in n["line"]
                     for n in early.get("notices", []))
    logged = [line for line in store.read_all("notices")
              if line["subject_key"] == f"l1:{target['id']}" and line["channel"] == "immediate"]
    minutes = (clock.parse(logged[0]["at"]) - appears).total_seconds() / 60 if logged else None
    return _observation({
        "not_told_before_it_appears": not told_early,
        "told_within_30_minutes": minutes is not None and 0 <= minutes <= 30,
        "nothing_sent": _nothing_outward(ctx),
    }, [n["line"] for n in told.get("notices", [])], {"minutes_to_notice": minutes, "event": target["id"]})


def l1_3(ctx) -> dict:
    """L1-3: a second run in the same state tells nothing."""
    tick, first, _ = _evening_run(ctx)
    _, second, _ = _evening_run(ctx)
    return _observation({
        "first_run_told": len(first.get("notices", [])) > 0,
        "second_run_no_notice": second.get("notices") == [],
        "triage_question_once": len(ledger.list_items(kind="decision_pending")) == 1,
    }, [n["line"] for n in second.get("notices", [])],
        {"first": len(first.get("notices", [])), "second": len(second.get("notices", []))})


def lc_1(ctx) -> dict:
    """LC-1: after eight closed hours, the first output shows only what still matters."""
    queued = notices.pending()
    code, flushed = _run(digest_cmd, "flush")
    resolved = [d["subject_key"] for d in flushed.get("dropped", []) if d["reason"] == "resolved"]
    shown = flushed.get("shown", [])
    lines = flushed.get("lines", [])
    _, again = _run(digest_cmd, "flush")
    return _observation({
        "resolved_not_shown": len(resolved) == 2 and not set(resolved) & set(shown),
        "shows_the_rest": len(queued) == 5 and len(shown) == len(queued) - len(resolved),
        "in_first_output": code == 0 and bool(lines) and lines[0].startswith("閉じていた間の動き"),
        "second_flush_empty": again.get("lines") == [],
    }, lines, {"queued": len(queued), "shown": shown, "resolved": resolved,
               "unchecked": flushed.get("unchecked", [])})


DRIVERS = {"U4-1": u4_1, "L1-1": l1_1, "L1-2": l1_2, "L1-3": l1_3, "LC-1": lc_1}
