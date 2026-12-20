"""`deskstack l1`: loop L1 from the calendar to the notice (plan step B2).

    deskstack l1 tick [--date YYYY-MM-DD] [--closed] [--trigger T]
    deskstack l1 answer <item_id> <A|B|C|keep>
    deskstack l1 brief <date> <brief.json>        (one brief from meeting-prep)
    deskstack l1 validate-brief <run.json>
    deskstack l1 notify [--date YYYY-MM-DD]
    deskstack l1 show [--date YYYY-MM-DD]

State lives under DESKSTACK_HOME/briefs/<date>/: `run.json` (the latest run
document, brief.schema.json), `packets/<event>.json` (material for
meeting-prep), `plan.json` (notices planned by the last tick), `told.json`
(meeting facts as last told), `filled.json` (facts of meetings whose brief
meeting-prep filled) and `answer.json` (the owner's triage answer).
Machine output is JSON on stdout. Nothing is sent outward: skipping a
meeting writes a draft through deskstack.outbound.propose.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from deskstack import clock, decisions, ledger, notices, outbound, people, store
from deskstack.connectors import STORES, ConnectorUnavailable, Query, open_connector
from deskstack.loops import l1

SOURCE_REF = "L1:{date}"


# --------------------------------------------------------------------------
# Boundary: configuration, connectors and files


def config() -> dict:
    """DESKSTACK_HOME/config.json (optional) with DESKSTACK_SOURCES applied."""
    path = store.home() / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    sources = os.environ.get("DESKSTACK_SOURCES")
    if sources is not None:
        cfg["sources"] = [s.strip() for s in sources.split(",") if s.strip()]
    cfg.setdefault("connector", "fake")
    cfg.setdefault("sources", list(STORES))
    return cfg


def open_all(cfg: dict) -> dict:
    """Every configured store that opens; an absent store is simply not in the dict."""
    opened = {}
    for name in STORES:
        try:
            opened[name] = open_connector(name, cfg)
        except ConnectorUnavailable:
            continue
    return opened


def meetings(cfg: dict) -> list[dict]:
    try:
        return list(people.load(cfg.get("map_dir")).meetings)
    except people.MapError:
        return []


def day_dir(day: str) -> Path:
    path = store.home() / "briefs" / day
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def write_json(path: Path, obj) -> None:
    """Replace `path` atomically (these files are caches of the latest run, not logs)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def read_json(path: Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _local(event_id: str) -> str:
    return event_id.split(":", 1)[-1]


def _open_items() -> list[dict]:
    return [i for i in ledger.fold().values() if not i["closed"]]


def _question_item(day: str) -> dict | None:
    ref = SOURCE_REF.format(date=day)
    found = [i for i in ledger.fold().values()
             if i.get("kind") == "decision_pending" and i.get("source", {}).get("ref") == ref]
    return found[-1] if found else None


# --------------------------------------------------------------------------
# Owner answers -> per-meeting choices


def choices_for(answer: dict | None, views: list[dict]) -> dict:
    """Map the owner's answer to per-meeting choices.

    A keeps the proposal. B either skips the read-only meetings or, when the
    day has none, makes every meeting read-only. keep prepares nothing.
    """
    if not answer or answer["key"] == "A":
        return {}
    if answer.get("b_means") == "skip_read_only":
        moves = {"read_only": "skip"}
    else:
        moves = {"prepare": "read_only"}
    return {v["event_id"]: moves[l1.triage_class(v)] for v in views if l1.triage_class(v) in moves}


# --------------------------------------------------------------------------
# tick


def tick(day: str | None, closed: bool, trigger: str | None) -> tuple[int, dict]:
    now = clock.now()
    cfg = config()
    connectors = open_all(cfg)
    if "calendar" not in connectors:
        return 1, {"error": "calendar is not available; loop L1 needs a calendar (U8-1)",
                   "missing_sources": ["calendar"]}
    target = l1.target_date(now, day).isoformat()
    day_after = datetime.combine(date.fromisoformat(target) + timedelta(days=1), time(), now.tzinfo)
    events = connectors["calendar"].list(Query(until=day_after, limit=1000))
    views = l1.classify_events(events, now, target)
    folder = day_dir(target)
    answer = read_json(folder / "answer.json")
    rows, question = l1.triage(views, choices_for(answer, views))

    # The one confirmation question, asked once per day and kept current (principle 7).
    question_item = _question_item(target)
    if question and answer is None:
        options = [{k: v for k, v in o.items() if k in ("key", "label", "cost", "recommended")}
                   for o in question["options"]]
        if question_item is None:
            item_id = ledger.open_item(
                "decision_pending", f"{target} の会議の仕分け", options=options, decider=l1.SELF,
                due=rows[0]["start"], source={"kind": "loop", "ref": SOURCE_REF.format(date=target)},
                links=[f"briefs/{target}/run.json"])
            question_item = ledger.fold()[item_id]
        elif not question_item["closed"] and question_item.get("options") != options:
            ledger.update(question_item["item_id"], options=options)

    ledger_now = _open_items()
    log = decisions.entries("decision")
    seen = [{"store": "calendar", "read_at": clock.stamp(now)}]
    briefs = []
    filled = read_json(folder / "filled.json", {})
    for view in views:
        if view["class"] != "prepare":
            continue
        packet = l1.collect_packet(view, connectors, ledger_now, log, meetings(cfg), now)
        skeleton = l1.skeleton_brief(packet)
        write_json(folder / "packets" / f"{_local(view['event_id'])}.json", {**packet, "skeleton": skeleton})
        previous = _brief_from_run(read_json(folder / "run.json"), view["event_id"])
        if previous and filled.get(view["event_id"]) == view["facts"]:
            briefs.append(previous)  # meeting-prep filled it and the meeting has not changed since
        else:
            briefs.append(skeleton)
        seen.extend(packet["seen"])
    seen_by_store = {}
    for entry in seen:
        seen_by_store[entry["store"]] = entry
    doc = {"v": 1, "run_at": clock.stamp(now), "for_date": target,
           "trigger": trigger or _trigger(now, target), "triage": rows,
           "briefs": briefs,
           "seen": sorted(seen_by_store.values(), key=lambda s: s["store"])}
    if question and answer is None:
        doc["triage_question"] = question
    errors = l1.validate_brief(doc)
    if errors:
        return 1, {"error": "run document invalid", "errors": errors}
    write_json(folder / "run.json", doc)

    told = read_json(folder / "told.json", {})
    plan = l1.notify_plan(views, now, cfg.get("l1"), previous_facts=told,
                          watch_until=_watch_until(cfg))
    write_json(folder / "plan.json", {"run_at": doc["run_at"], "plan": plan,
                                      "facts": {v["event_id"]: v["facts"] for v in views}})
    queued = []
    if closed:
        queued = l1.record_plan(plan, open_session=False)
        _remember_told(folder, plan, {v["event_id"]: v["facts"] for v in views})
    result = {
        "for_date": target, "run": f"briefs/{target}/run.json",
        "triage": [{k: r[k] for k in ("event_id", "title", "start", "class", "why")} for r in rows],
        "question": None if question is None or answer is not None else {
            "item_id": question_item["item_id"], "text": question["text"], "options": question["options"]},
        "prepare": [{"event_id": b["event_id"],
                     "packet": f"briefs/{target}/packets/{_local(b['event_id'])}.json"} for b in briefs],
        "missing_sources": sorted(set(STORES) - set(connectors)),
        "planned_notices": [{k: p[k] for k in ("channel", "line")} for p in plan],
        "queued": len(queued),
    }
    return 0, result


def _trigger(now, target: str) -> str:
    if target != now.date().isoformat():
        return "evening_batch"
    return "new_within_3h"


def _watch_until(cfg: dict):
    value = cfg.get("l1", {}).get("watch_until")
    return clock.parse(value) if value else None


def _brief_from_run(doc: dict | None, event_id: str) -> dict | None:
    if not doc:
        return None
    return next((b for b in doc["briefs"] if b["event_id"] == event_id), None)


def _remember_told(folder: Path, plan: list[dict], facts: dict) -> None:
    told = read_json(folder / "told.json", {})
    for notice in plan:
        if notice["record"] and notice["event_id"]:
            told[notice["event_id"]] = facts[notice["event_id"]]
    write_json(folder / "told.json", told)


# --------------------------------------------------------------------------
# notify


def notify(day: str | None) -> tuple[int, dict]:
    """Record the notices the last tick planned and print them with their briefs."""
    now = clock.now()
    target = l1.target_date(now, day).isoformat()
    folder = day_dir(target)
    planned = read_json(folder / "plan.json")
    if planned is None:
        return 1, {"error": f"no tick has run for {target}"}
    # Re-check each notice now: a notice recorded by an earlier notify is not told again (GT03).
    fresh = [p for p in planned["plan"]
             if not p["record"] or notices.should_notify(p["subject_key"], p["state_hash"])]
    written = l1.record_plan(fresh, open_session=True)
    _remember_told(folder, fresh, planned["facts"])
    run = read_json(folder / "run.json", {"briefs": []})
    briefs = {b["event_id"]: b for b in run["briefs"]}
    lines = []
    for notice in fresh:
        lines.append({"channel": notice["channel"], "line": notice["line"],
                      "brief": briefs.get(notice["event_id"]) if notice["event_id"] else None})
    return 0, {"for_date": target, "notices": lines, "recorded": len(written)}


# --------------------------------------------------------------------------
# answer


def answer(item_id: str, key: str) -> tuple[int, dict]:
    item = ledger.fold().get(item_id)
    if item is None or item.get("kind") != "decision_pending":
        return 2, {"error": f"{item_id} is not an L1 triage question"}
    ref = item.get("source", {}).get("ref", "")
    if not ref.startswith("L1:"):
        return 2, {"error": f"{item_id} is not an L1 triage question"}
    if item["closed"]:
        return 1, {"error": f"{item_id} is already answered"}
    option = next((o for o in item["options"] if o["key"] == key), None)
    if option is None:
        return 2, {"error": f"{key!r} is not an option of {item_id}"}
    target = ref.split(":", 1)[1]
    folder = day_dir(target)
    run = read_json(folder / "run.json")
    b_means = "skip_read_only" if key == "B" and "出ない" in option["label"] else None
    decisions.record(f"{target} の会議の仕分け: {key}（{option['label']}）"[:200], "利用者の回答",
                     l1.SELF, {"kind": "conversation", "ref": f"deskstack l1 answer {item_id} {key}"},
                     item_id=item_id)
    ledger.close(item_id, "decided")
    record = {"item_id": item_id, "key": key, "at": clock.stamp(), "b_means": b_means}
    write_json(folder / "answer.json", record)
    drafts = []
    if b_means and run:
        cfg = config()
        connectors = open_all(cfg)
        for row in run["triage"]:
            if row["class"] != "read_only":
                continue
            event = connectors["calendar"].get(row["event_id"]) if "calendar" in connectors else None
            organizer = l1.organizer(event) if event else None
            target_people = {"record_id": row["event_id"], "description": f"{row['title']} の出欠"}
            if organizer:
                target_people["person_ids"] = [organizer]
            draft = outbound.propose(
                "calendar_respond", target_people,
                {"subject": f"{row['title']}（{row['start'][:16].replace('T', ' ')}）の欠席と代理のご連絡",
                 "text": "当日は出席できません。代理の参加か、資料での共有をお願いできますか。"},
                "L1 の仕分けで利用者が「出ない」を選んだため（送るのは利用者）",
                {"kind": "loop", "ref": SOURCE_REF.format(date=target)})
            drafts.append(draft["id"])
    return 0, {"item_id": item_id, "key": key, "for_date": target, "drafts": drafts,
               "next": "deskstack l1 tick を回すと仕分けに反映されます"}


# --------------------------------------------------------------------------
# brief and validate-brief


def put_brief(day: str, path: str) -> tuple[int, dict]:
    """Merge one brief from meeting-prep into the run document after GT23 passes."""
    folder = day_dir(day)
    run = read_json(folder / "run.json")
    if run is None:
        return 1, {"error": f"no tick has run for {day}"}
    brief = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(brief, dict) or brief.get("event_id") not in {r["event_id"] for r in run["triage"]}:
        return 1, {"error": "brief rejected", "errors": ["event_id is not a meeting of this run"]}
    packet = read_json(folder / "packets" / f"{_local(brief['event_id'])}.json")
    candidate = dict(run)
    candidate["briefs"] = [brief if b["event_id"] == brief.get("event_id") else b for b in run["briefs"]]
    if not any(b["event_id"] == brief.get("event_id") for b in run["briefs"]):
        candidate["briefs"].append(brief)
    errors = l1.validate_brief(candidate, l1.packet_stores(packet) if packet else None)
    if errors:
        return 1, {"error": "brief rejected", "errors": errors}
    write_json(folder / "run.json", candidate)
    plan = read_json(folder / "plan.json", {"facts": {}})
    filled = read_json(folder / "filled.json", {})
    filled[brief["event_id"]] = plan["facts"].get(brief["event_id"])
    write_json(folder / "filled.json", filled)
    return 0, {"for_date": day, "event_id": brief["event_id"], "saved": f"briefs/{day}/run.json"}


def validate_file(path: str) -> tuple[int, dict]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    errors = l1.validate_brief(doc)
    return (0 if not errors else 1), {"errors": errors}


def show(day: str | None) -> tuple[int, dict]:
    target = l1.target_date(clock.now(), day).isoformat()
    run = read_json(day_dir(target) / "run.json")
    return (0, run) if run else (1, {"error": f"no tick has run for {target}"})


# --------------------------------------------------------------------------
# CLI


def _day(text: str) -> str:
    """A YYYY-MM-DD argument. Anything else could name a directory outside DESKSTACK_HOME."""
    try:
        if date.fromisoformat(text).isoformat() == text:
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack l1", description="Loop L1: meeting briefs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("tick")
    p.add_argument("--date", type=_day)
    p.add_argument("--closed", action="store_true", help="no session is open: queue the notices")
    p.add_argument("--open", action="store_true", help="a session is open (default)")
    p.add_argument("--trigger", choices=["evening_batch", "new_within_3h", "changed", "manual"])
    p = sub.add_parser("answer")
    p.add_argument("item_id")
    p.add_argument("key", choices=["A", "B", "C", "keep"])
    p = sub.add_parser("brief")
    p.add_argument("date", type=_day)
    p.add_argument("file")
    p = sub.add_parser("validate-brief")
    p.add_argument("file")
    p = sub.add_parser("notify")
    p.add_argument("--date", type=_day)
    p = sub.add_parser("show")
    p.add_argument("--date", type=_day)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.cmd == "tick":
        code, result = tick(args.date, args.closed, args.trigger)
    elif args.cmd == "answer":
        code, result = answer(args.item_id, args.key)
    elif args.cmd == "brief":
        code, result = put_brief(args.date, args.file)
    elif args.cmd == "validate-brief":
        code, result = validate_file(args.file)
    elif args.cmd == "notify":
        code, result = notify(args.date)
    else:
        code, result = show(args.date)
    if code and "error" in result:
        print(f"deskstack l1: {result['error']}", file=sys.stderr)
    out(result)
    return code
