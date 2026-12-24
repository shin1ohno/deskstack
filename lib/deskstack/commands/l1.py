"""`deskstack l1`: loop L1 from the calendar to the notice (plan step B2).

    deskstack l1 tick [--date YYYY-MM-DD] [--closed] [--trigger T]
    deskstack l1 answer <item_id> <A|B|C|keep>
    deskstack l1 brief <date> <brief.json>        (one brief from meeting-prep)
    deskstack l1 validate-brief <run.json>
    deskstack l1 notify [--date YYYY-MM-DD]
    deskstack l1 show [--date YYYY-MM-DD]

State lives under DESKSTACK_HOME/briefs/<date>/: `run.json` (the latest run
document, brief.schema.json), `packets/<event>.json` (material for
meeting-prep, deleted the day after the meetings), `plan.json` (notices
planned by the last tick), `told.json` (meeting facts as last told),
`covered.json` (when a run last told about the whole day), `filled.json`
(facts of meetings whose brief meeting-prep filled) and `answer.json` (the
owner's triage answer).

Every command that writes holds the turn of L1 (gate GT27,
deskstack.loops.lease) and exits 3 when the run named by DESKSTACK_RUN is no
longer the current one. `tick --closed` is the last step of an unattended
run, so it also marks that run as succeeded.
Machine output is JSON on stdout. Nothing is sent outward: skipping a
meeting writes a draft through deskstack.outbound.propose.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from deskstack import clock, decisions, envprobe, ledger, outbound, people, store
from deskstack.connectors import (CONFIGURE, STORES, ConnectorIncomplete, ConnectorUnavailable, Query, harness,
                                  open_connector)
from deskstack.loops import l1, lease

SOURCE_REF = "L1:{date}"


# --------------------------------------------------------------------------
# Boundary: configuration, connectors and files


def config() -> dict:
    """DESKSTACK_HOME/config.json (optional) with DESKSTACK_SOURCES applied. `connector` is None when none is named."""
    return envprobe.connector_config()


def settings(cfg: dict) -> dict:
    """The `l1` part of the configuration, with the batch time that the timetable of L1 uses."""
    entry = next(entry for entry in envprobe.loops_config()["loops"] if entry["loop"] == l1.LOOP)
    own = cfg.get("l1", {})
    return {**l1.DEFAULT_CONFIG, **own, "batch_at": l1.batch_time(l1.timetable(entry, own))}


def open_all(cfg: dict, quiet: bool = False) -> dict:
    """Every configured store that opens; an absent store is simply not in the dict.

    When no connector is named, stderr says what to write in config.json, unless `quiet`.
    """
    if cfg["connector"] is None and not quiet:
        print(f"deskstack: {CONFIGURE}", file=sys.stderr)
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


def sweep_packets(now: datetime) -> None:
    """Delete the packets of past days: they hold mail and invitation texts that no later step reads."""
    for folder in (store.home() / "briefs").glob("*/packets"):
        try:
            past = date.fromisoformat(folder.parent.name) < now.date()
        except ValueError:
            continue
        if past:
            if sys.version_info >= (3, 12):
                shutil.rmtree(folder, onexc=_already_gone)
            else:
                shutil.rmtree(folder, onerror=_already_gone)


def _already_gone(_function, _path, error) -> None:
    error = error if isinstance(error, BaseException) else error[1]  # onerror passes exc_info
    if not isinstance(error, FileNotFoundError):  # another process sweeps the same folder
        raise error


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


def _calendar_reaches(cfg: dict, now: datetime, target: date) -> tuple[bool, list[date]]:
    """(whether every day from today to `target` was read in full, the past days before them that were not).

    Only the harness connector can tell. For another one its own word on the whole calendar counts.
    """
    if cfg["connector"] != "harness":
        return True, []
    read, first = harness.calendar_read(), min(now.date(), target)
    since, until = (datetime.combine(day, time(), now.tzinfo) for day in (first, target + timedelta(days=1)))
    return read.covers(since, until), read.missing_days(l1.past_days(first), now.tzinfo)


def tick(day: str | None, closed: bool, trigger: str | None) -> tuple[int, dict]:
    now = clock.now()
    cfg = config()
    if cfg["connector"] is None:
        return 1, {"error": "no connector is configured; loop L1 needs a calendar", "configure": CONFIGURE}
    connectors = open_all(cfg)
    if "calendar" not in connectors:
        return 1, {"error": "calendar is not available; loop L1 needs a calendar (U8-1)",
                   "missing_sources": ["calendar"]}
    sweep_packets(now)
    l1_config = settings(cfg)
    target_day = l1.target_date(now, day, l1_config["batch_at"])
    target = target_day.isoformat()
    day_after = datetime.combine(target_day + timedelta(days=1), time(), now.tzinfo)
    try:
        events, reason = connectors["calendar"].list(Query(until=day_after, limit=l1.READ_LIMIT)), None
    except ConnectorIncomplete as exc:
        events, reason = exc.records, exc.reason
    reached, missing_days = _calendar_reaches(cfg, now, target_day)
    if not reached:
        reason = reason if reason not in (None, "body_cut") else "not_covered"
    elif cfg["connector"] == "harness" and len(events) < l1.READ_LIMIT:
        reason = None  # what is missing lies on `missing_days`; at the limit, the oldest meetings were dropped
    # A cut text leaves every meeting in place. For any other reason a meeting may be missing, and the
    # question, the briefs and the notices would all rest on a day that looks emptier than it is.
    if reason not in (None, "body_cut"):
        return 1, {"error": f"the calendar was read only in part ({reason})", "missing_sources": ["calendar"]}
    views = l1.classify_events(events, now, target, missing_days)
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
    briefs, partial = [], set()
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
        partial.update(packet["missing_sources"])
    seen_by_store = {}
    for entry in seen:
        seen_by_store[entry["store"]] = entry
    doc = {"v": 1, "run_at": clock.stamp(now), "for_date": target,
           "trigger": trigger or _trigger(now, target), "triage": rows,
           "briefs": briefs, "missing_days": [day.isoformat() for day in missing_days],
           "seen": sorted(seen_by_store.values(), key=lambda s: s["store"])}
    if question and answer is None:
        doc["triage_question"] = question
    errors = l1.validate_brief(doc)
    if errors:
        return 1, {"error": "run document invalid", "errors": errors}
    write_json(folder / "run.json", doc)

    told = read_json(folder / "told.json", {})
    covered = read_json(folder / "covered.json")
    plan = l1.notify_plan(views, now, l1_config, previous_facts=told, watch_until=_watch_until(),
                          covered_at=clock.parse(covered["run_at"]) if covered else None, missing_days=missing_days)
    planned = {"run_at": doc["run_at"], "plan": plan, "facts": {v["event_id"]: v["facts"] for v in views},
               "covers": (l1.is_evening_run(now, target_day, l1_config["batch_at"])
                          or target_day == now.date() and covered is None)}
    write_json(folder / "plan.json", planned)
    queued = _give(folder, planned, open_session=False) if closed else []
    result = {
        "for_date": target, "run": f"briefs/{target}/run.json",
        "triage": [{k: r[k] for k in ("event_id", "title", "start", "class", "why")} for r in rows],
        "question": None if question is None or answer is not None else {
            "item_id": question_item["item_id"], "text": question["text"], "options": question["options"]},
        "prepare": [{"event_id": b["event_id"],
                     "packet": f"briefs/{target}/packets/{_local(b['event_id'])}.json"} for b in briefs],
        "missing_sources": sorted(set(STORES) - set(connectors) | partial),
        "missing_days": doc["missing_days"],
        "planned_notices": [{k: p[k] for k in ("channel", "line")} for p in plan],
        "queued": len(queued),
    }
    return 0, result


def _target(day: str | None) -> str:
    return l1.target_date(clock.now(), day, settings(config())["batch_at"]).isoformat()


def _trigger(now, target: str) -> str:
    if target != now.date().isoformat():
        return "evening_batch"
    return "new_within_3h"


def _watch_until() -> datetime | None:
    """The end of the watch period, which `deskstack setup approve` writes to env.json."""
    value = (envprobe.read() or {}).get("watch_until")
    return clock.parse(value) if value else None


def _brief_from_run(doc: dict | None, event_id: str) -> dict | None:
    if not doc:
        return None
    return next((b for b in doc["briefs"] if b["event_id"] == event_id), None)


def _give(folder: Path, planned: dict, open_session: bool) -> list[dict]:
    """Give the notices of a plan and remember what the owner knows after it."""
    given = l1.record_plan(planned["plan"], open_session)
    told = read_json(folder / "told.json", {})
    for notice in planned["plan"]:  # a notice that was not given states what the owner already knows
        if notice["record"] and notice["event_id"]:
            told[notice["event_id"]] = planned["facts"][notice["event_id"]]
    write_json(folder / "told.json", told)
    if planned["covers"]:
        write_json(folder / "covered.json", {"run_at": planned["run_at"]})
    return given


def saved_facts() -> dict[str, list[dict]]:
    """The facts that runs last queued or told, by event id. A meeting that changed its day has several."""
    found: dict[str, list[dict]] = {}
    for path in (store.home() / "briefs").glob("*/told.json"):
        for event_id, facts in read_json(path).items():
            found.setdefault(event_id, []).append(facts)
    return found


def _view_now(event: dict, calendar, now: datetime) -> dict:
    """One meeting classified and triaged as a run that prepares its day would do it now."""
    day = clock.parse(event["data"]["start"]).astimezone(now.tzinfo).date()
    until = datetime.combine(day + timedelta(days=1), time(), now.tzinfo)
    try:
        events = calendar.list(Query(until=until, limit=l1.READ_LIMIT))
    except ConnectorIncomplete as exc:
        events = exc.records
    except ConnectorUnavailable:
        events = []
    _, missing_days = _calendar_reaches(config(), now, day)
    views = l1.classify_events([e for e in events if e["id"] != event["id"]] + [event], now, day, missing_days)
    l1.triage(views, choices_for(read_json(store.home() / "briefs" / day.isoformat() / "answer.json"), views))
    return next(view for view in views if view["event_id"] == event["id"])


def moved_notice(entry: dict, connectors: dict, saved: dict[str, list[dict]], now: datetime) -> dict | None:
    """What a flush tells instead of a queued notice whose meeting has moved, or None (`loops.l1.moved_notice`)."""
    rule = entry.get("recheck", {})
    event_id = rule.get("ref")
    if rule.get("kind") != "event_upcoming" or event_id not in saved:
        return None
    event = connectors["calendar"].get(event_id)
    if event is None:
        return None
    return l1.moved_notice(entry, _view_now(event, connectors["calendar"], now), saved[event_id], now)


def remember_moved(moved: list[dict], now: datetime) -> None:
    """Save the facts that a flush told, where the next run about that day looks for them."""
    for notice in moved:
        day = clock.parse(notice["facts"]["start"]).astimezone(now.tzinfo).date()
        path = day_dir(day.isoformat()) / "told.json"
        write_json(path, {**read_json(path, {}), notice["event_id"]: notice["facts"]})


# --------------------------------------------------------------------------
# notify


def notify(day: str | None) -> tuple[int, dict]:
    """Record the notices the last tick planned and print them with their briefs."""
    target = _target(day)
    folder = day_dir(target)
    planned = read_json(folder / "plan.json")
    if planned is None:
        return 1, {"error": f"no tick has run for {target}"}
    given = _give(folder, planned, open_session=True)
    run = read_json(folder / "run.json", {"briefs": []})
    briefs = {b["event_id"]: b for b in run["briefs"]}
    lines = []
    for notice in (p for p in planned["plan"] if p in given or not p["record"]):
        lines.append({"channel": notice["channel"], "line": notice["line"],
                      "brief": briefs.get(notice["event_id"]) if notice["event_id"] else None})
    return 0, {"for_date": target, "notices": lines, "recorded": len(given)}


# --------------------------------------------------------------------------
# answer


def _organizers(event_ids: list[str]) -> dict[str, str | None]:
    """Who invited to each meeting. A meeting that cannot be read now is left out: its draft names nobody."""
    calendar, found = open_all(config()).get("calendar"), {}
    for event_id in event_ids if calendar else []:
        try:
            event = calendar.get(event_id)
        except ConnectorUnavailable:
            continue
        found[event_id] = l1.organizer(event) if event else None
    return found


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
    skipped = [row for row in run["triage"] if row["class"] == "read_only"] if b_means and run else []
    # Every read comes before the first write, so a read that fails cannot leave the answer half recorded.
    organizers = _organizers([row["event_id"] for row in skipped]) if skipped else {}
    decisions.record(f"{target} の会議の仕分け: {key}（{option['label']}）"[:200], "利用者の回答",
                     l1.SELF, {"kind": "conversation", "ref": f"deskstack l1 answer {item_id} {key}"},
                     item_id=item_id)
    ledger.close(item_id, "decided")
    record = {"item_id": item_id, "key": key, "at": clock.stamp(), "b_means": b_means}
    write_json(folder / "answer.json", record)
    drafts = []
    for row in skipped:
        target_people = {"record_id": row["event_id"], "description": f"{row['title']} の出欠"}
        if organizers.get(row["event_id"]):
            target_people["person_ids"] = [organizers[row["event_id"]]]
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
    target = _target(day)
    run = read_json(day_dir(target) / "run.json")
    return (0, run) if run else (1, {"error": f"no tick has run for {target}"})


# --------------------------------------------------------------------------
# CLI


def calendar_day(text: str) -> str:
    """A YYYY-MM-DD argument. Anything else could name a directory outside DESKSTACK_HOME."""
    try:
        if date.fromisoformat(text).isoformat() == text:
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}")


def _write(args) -> tuple[int, dict]:
    """The commands that write, each in the turn of L1. An owner's answer does not wait for a run to end."""
    try:
        with lease.writing(l1.LOOP, step=args.cmd != "answer") as held:
            if args.cmd == "answer":
                return answer(args.item_id, args.key)
            if args.cmd == "brief":
                return put_brief(args.date, args.file)
            if args.cmd == "notify":
                return notify(args.date)
            code, result = tick(args.date, args.closed, args.trigger)
            if args.closed and code == 0:
                held.succeed()
            return code, result
    except lease.Refused as exc:
        return exc.exit_code, {"error": f"[{exc.gate}] {exc}", "gate": exc.gate}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack l1", description="Loop L1: meeting briefs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("tick")
    p.add_argument("--date", type=calendar_day)
    p.add_argument("--closed", action="store_true", help="no session is open: queue the notices")
    p.add_argument("--open", action="store_true", help="a session is open (default)")
    p.add_argument("--trigger", choices=["evening_batch", "new_within_3h", "changed", "manual"])
    p = sub.add_parser("answer")
    p.add_argument("item_id")
    p.add_argument("key", choices=["A", "B", "C", "keep"])
    p = sub.add_parser("brief")
    p.add_argument("date", type=calendar_day)
    p.add_argument("file")
    p = sub.add_parser("validate-brief")
    p.add_argument("file")
    p = sub.add_parser("notify")
    p.add_argument("--date", type=calendar_day)
    p = sub.add_parser("show")
    p.add_argument("--date", type=calendar_day)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.cmd == "validate-brief":
        code, result = validate_file(args.file)
    elif args.cmd == "show":
        code, result = show(args.date)
    else:
        code, result = _write(args)
    if code and "error" in result:
        print(f"deskstack l1: {result['error']}", file=sys.stderr)
    out(result)
    return code
