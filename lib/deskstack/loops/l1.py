"""Loop L1: meeting briefs, the scripted half (principle 19).

The steps that need no model live here as plain functions:

1. `classify_events`: what changed about each meeting of the target day,
   compared with the previous meeting of the same series.
2. `triage`: which meetings get a brief (gate GT24: thin meetings never do)
   and the one confirmation question for the owner (principle 7).
3. `collect_packet`: the material a brief may use, every body kept as data
   (principle 11) and every source stamped with the time it was read.
4. `skeleton_brief`: the parts of a brief a script can fill.
5. `validate_brief`: the shape every brief must have (gate GT23).
6. `notify_plan` and `record_plan`: when to tell the owner, at most once per
   state (GT03 through `deskstack.notices`).

Nothing here sends anything outward. A meeting the owner chooses to skip gets
a draft through `deskstack.outbound.propose` (in `deskstack.commands.l1`).
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from datetime import date, datetime, time, timedelta, tzinfo

from deskstack import clock, contracts, notices, store
from deskstack.connectors.base import ConnectorIncomplete, ConnectorUnavailable, Query
from deskstack.loops import schedule

SELF = "p-self"
LOOP = "L1"

# Changes found by classify_events, in the order they win when several hold.
CHANGES = ("self_only", "declined", "unknown", "new", "materials_added", "agenda_changed",
           "attendees_changed", "time_changed", "unchanged_recurring")

# Meetings that never get a brief (gate GT24, applied in triage_class).
THIN = ("self_only", "declined", "unchanged_recurring")

# Triage class for every other change (plan B1 step 2). "skip" is set only by the owner.
CLASS_OF = {
    "new": "read_only",               # becomes prepare when the invitation carries material
    "unknown": "read_only",           # the same: nobody can say that it did not change
    "materials_added": "prepare",
    "agenda_changed": "prepare",
    "attendees_changed": "read_only",
    "time_changed": "read_only",
}

WHY_JA = {
    "new": "新しい会議", "unknown": "前回と比べられない", "materials_added": "資料の追加", "agenda_changed": "議題の変更",
    "attendees_changed": "参加者の変更", "time_changed": "時刻の変更",
    "unchanged_recurring": "変化のない定例", "self_only": "自分だけの予定",
    "declined": "辞退済み", "user_choice": "利用者の選択",
}
CLASS_JA = {"prepare": "ブリーフあり", "read_only": "読むだけ", "skip": "出ない（連絡は下書き）"}
FIELD_JA = {"title": "件名", "time": "時刻", "attendees": "参加者", "materials": "資料",
            "agenda": "議題", "response": "出欠", "status": "状態"}

DEFAULT_CONFIG = {"batch_at": "17:00", "immediate_within_minutes": 180, "lookback_days": 14, "max_reads": 3}

# The one notice that is about no meeting. It names days and nothing else: the event itself could not be read.
MISSING_KEY = "l1:missing-days"
MISSING_JA = "L1: 予定を読めなかった日があります: {}。その日より前の回とは比べていません"

READ_LIMIT = 10_000  # records of one query. A connector raises ConnectorIncomplete above it

PACKET_STORES = ("calendar", "mail", "chat", "linear", "docs")


# --------------------------------------------------------------------------
# 1. What changed


def _start(event: dict) -> datetime:
    return clock.parse(event["data"]["start"])


def _end(event: dict) -> datetime:
    return clock.parse(event["data"]["end"])


def _attendee_keys(event: dict) -> list[str]:
    keys = []
    for attendee in event.get("people", {}).get("attendees", []):
        person = attendee["person"]
        keys.append(person.get("person_id") or person["display"])
    return sorted(set(keys))


def _attachments(event: dict) -> list[str]:
    return sorted({link["url"] for link in event.get("links", []) if link["rel"] == "attachment"})


def _description(event: dict) -> str:
    return (event["data"].get("description") or "").strip()


def event_facts(event: dict) -> dict:
    """The facts of a meeting a notice states. Equal facts mean an equal notice."""
    start, end = _start(event), _end(event)
    return {
        "title": event["title"],
        "start": event["data"]["start"],
        "minutes": int((end - start).total_seconds() // 60),
        "attendees": _attendee_keys(event),
        "attachments": _attachments(event),
        "agenda": hashlib.sha256(_description(event).encode("utf-8")).hexdigest()[:16],
        "response": event["data"]["self_response"],
        "status": event["data"].get("status", "confirmed"),
    }


def changed_fields(previous: dict, current: dict) -> list[str]:
    """Names (FIELD_JA keys) of the facts that differ between two event_facts."""
    pairs = (("title", "title"), ("time", "start"), ("time", "minutes"),
             ("attendees", "attendees"), ("materials", "attachments"),
             ("agenda", "agenda"), ("response", "response"), ("status", "status"))
    fields: list[str] = []
    for name, key in pairs:
        if previous.get(key) != current.get(key) and name not in fields:
            fields.append(name)
    return fields


def _previous_in_series(event: dict, events: list[dict]) -> dict | None:
    series = event["data"].get("series_id")
    if not series:
        return None
    start = _start(event)
    earlier = [e for e in events
               if e["id"] != event["id"] and e["data"].get("series_id") == series
               and e["data"].get("status", "confirmed") != "cancelled" and _start(e) < start]
    return max(earlier, key=_start) if earlier else None


def _change(event: dict, events: list[dict], missing_days: Collection[date], zone: tzinfo) -> str:
    data = event["data"]
    if data["self_only"]:  # an empty attendee list proves nothing: the source may have left them out
        return "self_only"
    if data["self_response"] == "declined":
        return "declined"
    previous = _previous_in_series(event, events)
    since = _start(previous).astimezone(zone).date() if previous else date.min
    if data.get("series_id") and any(day >= since for day in missing_days):
        return "unknown"  # a later meeting of the series may lie on such a day
    if previous is None:
        return "new"
    if set(_attachments(event)) - set(_attachments(previous)):
        return "materials_added"
    if _description(event) != _description(previous):
        return "agenda_changed"
    if _attendee_keys(event) != _attendee_keys(previous):
        return "attendees_changed"
    now_start, prev_start = _start(event), _start(previous)
    if (now_start.timetz(), _end(event) - now_start) != (prev_start.timetz(), _end(previous) - prev_start):
        return "time_changed"
    return "unchanged_recurring"


def timetable(entry: dict, config: dict) -> dict:
    """The schedule of L1. Its last fixed time is the batch time, from which a run prepares the next day.

    `batch_at` under `l1` in config.json moves that time. Both the timetable and `batch_time` come from
    here, so a run always starts when the evening begins.
    """
    table = schedule.timetable(entry)
    fixed = sorted(table.get("at", [DEFAULT_CONFIG["batch_at"]]))
    return {**table, "at": [*fixed[:-1], config.get("batch_at", fixed[-1])]}


def batch_time(table: dict) -> str:
    return table["at"][-1]


def target_date(now: datetime, for_date: str | None = None, batch_at: str = DEFAULT_CONFIG["batch_at"]) -> date:
    """The day a run prepares: `for_date`, else today until the batch time of a working day, else the next one."""
    if for_date:
        return date.fromisoformat(for_date)
    if schedule.is_working_day(now.date()) and now.time() < time.fromisoformat(batch_at):
        return now.date()
    return schedule.next_working_day(now.date())


def is_evening_run(now: datetime, target: date, batch_at: str = DEFAULT_CONFIG["batch_at"]) -> bool:
    """Whether a run at `now` is one that tells the owner about the meetings of `target` in advance."""
    return target > now.date() and target == target_date(now, batch_at=batch_at)


def past_days(first: date) -> list[date]:
    """The days before `first` that hold the earlier meetings to compare with."""
    return [first - timedelta(days=back) for back in range(DEFAULT_CONFIG["lookback_days"], 0, -1)]


def reads(now: datetime, for_date: str | None = None) -> list[dict]:
    """The connector calls that give a run at `now` what it needs to prepare `for_date`, else today or the next day.

    The first call is the one that a run cannot do without: the calendar from today to the end of the last
    day. It ends at a midnight, because the last meeting of a day may end at any minute of it. Each past day
    is a call of its own, so an event that may not be read hides one day and not all of them. The mail search
    names dates only: any other term would leave mail out, and the connector would then not count the period
    as read (contracts/connector.md).
    """
    days = [now.date(), schedule.next_working_day(now.date())]
    if for_date:
        days.append(date.fromisoformat(for_date))
    lookback = timedelta(days=DEFAULT_CONFIG["lookback_days"])

    def calendar(first: date, last: date) -> dict:
        since, until = (clock.stamp(datetime.combine(day, time(), now.tzinfo))
                        for day in (first, last + timedelta(days=1)))
        return {"tool": "mcp__claude_ai_Google_Calendar__list_events", "input": {"startTime": since, "endTime": until}}

    return [
        calendar(min(days), max(days)),
        {"tool": "mcp__claude_ai_Gmail__search_threads", "input": {"query": f"after:{now.date() - lookback:%Y/%m/%d}"}},
        *(calendar(day, day) for day in past_days(min(days))),
    ]


def classify_events(events: list[dict], now: datetime, for_date: str | date,
                    missing_days: Collection[date] = ()) -> list[dict]:
    """One view per meeting starting on `for_date` (in now's offset), ordered by start.

    `events` holds every calendar record the connector returned, including
    earlier meetings of the same series, which serve as the comparison.
    `missing_days` are the past days that were not read in full. A meeting
    of a series is `unknown` when one of them may hold its previous meeting.
    A view is {event_id, title, start, series_id, change, facts, event}.
    """
    day = date.fromisoformat(for_date) if isinstance(for_date, str) else for_date
    views = []
    for event in events:
        if event.get("kind") != "event" or event["data"].get("status") == "cancelled":
            continue
        if _start(event).astimezone(now.tzinfo).date() != day:
            continue
        views.append({
            "event_id": event["id"], "title": event["title"], "start": event["data"]["start"],
            "series_id": event["data"].get("series_id"), "change": _change(event, events, missing_days, now.tzinfo),
            "facts": event_facts(event), "event": event,
        })
    return sorted(views, key=lambda v: (_start(v["event"]), v["event_id"]))


# --------------------------------------------------------------------------
# 2. Triage and the confirmation question


def triage_class(view: dict) -> str:
    """Gate GT24: self-only, declined and unchanged recurring meetings never get a brief."""
    change = view["change"]
    if change in THIN:
        return "no_brief"
    if change in ("new", "unknown") and view["facts"]["attachments"]:
        return "prepare"
    return CLASS_OF[change]


def triage(views: list[dict], choices: dict[str, str] | None = None) -> tuple[list[dict], dict | None]:
    """Triage rows (brief.schema.json $defs/triage) and the one question to the owner.

    `choices` maps event_id to a class the owner picked ("skip", "prepare",
    "read_only"); such a row carries why = user_choice. A no_brief meeting
    stays no_brief whatever is chosen. The question is None when no meeting
    needs a decision.
    """
    choices = choices or {}
    rows = []
    for view in views:
        proposed = triage_class(view)
        chosen = choices.get(view["event_id"])
        row = {"event_id": view["event_id"], "title": view["title"][:200], "start": view["start"],
               "class": proposed, "why": view["change"]}
        if chosen and proposed != "no_brief" and chosen != proposed:
            row["class"], row["why"] = chosen, "user_choice"
        rows.append(row)
        view["class"], view["why"] = row["class"], row["why"]
    return rows, _question(rows)


def _question(rows: list[dict]) -> dict | None:
    prepare = [r for r in rows if r["class"] == "prepare"]
    read_only = [r for r in rows if r["class"] == "read_only"]
    if not prepare and not read_only:
        return None
    options = [{"key": "A", "label": f"提案どおり（準備 {len(prepare)} 件、読むだけ {len(read_only)} 件）",
                "cost": "準備する会議ごとにブリーフを作ります（数分）", "recommended": True}]
    if read_only:
        options.append({"key": "B", "label": f"読むだけの {len(read_only)} 件は出ない（辞退か代理の連絡を下書き）",
                        "cost": "連絡は下書きまでで、送るのは利用者です"})
    else:
        options.append({"key": "B", "label": "すべて読むだけにする（ブリーフを作らない）",
                        "cost": "決めることの整理を会議の場で行うことになります"})
    options.append({"key": "keep", "label": "今のまま（仕分けせず、予定も変えない）",
                    "cost": "会議ごとの準備は利用者が自分で決めます"})
    return {"text": f"{rows[0]['start'][:10]} の会議 {len(rows)} 件の仕分けをこの案で進めてよいですか？",
            "options": options}


# --------------------------------------------------------------------------
# 3. Material for a brief


def _person_ids(event: dict) -> list[str]:
    ids = []
    for attendee in event.get("people", {}).get("attendees", []):
        person_id = attendee["person"].get("person_id")
        if person_id and person_id != SELF:
            ids.append(person_id)
    return sorted(set(ids))


def organizer(event: dict) -> str | None:
    for attendee in event.get("people", {}).get("attendees", []):
        if attendee.get("organizer"):
            return attendee["person"].get("person_id")
    return None


def _involves(record: dict, people: set[str]) -> bool:
    found = set()
    group = record.get("people", {})
    if "from" in group:
        found.add(group["from"].get("person_id"))
    for key in ("to", "cc"):
        found.update(p.get("person_id") for p in group.get(key, []))
    found.update(a["person"].get("person_id") for a in group.get("attendees", []))
    return bool(found & people)


def _record_view(record: dict) -> dict:
    """A record as the packet carries it: the body stays a data block (principle 11)."""
    return {"id": record["id"], "title": record["title"], "at": record["at"],
            "updated_at": record["updated_at"], "people": record.get("people", {}),
            "links": record.get("links", []), "body": {"role": "data", "text": record["body"]["text"]},
            "data": record.get("data", {})}


def _meeting(meetings: list[dict], series_id: str | None) -> dict | None:
    return next((m for m in meetings if series_id and m["series_id"] == series_id), None)


def collect_packet(view: dict, connectors: dict, ledger_items: list[dict], decisions: list[dict],
                   meetings: list[dict], now: datetime, lookback_days: int | None = None) -> dict:
    """Everything a brief for this meeting may use, with the time each store was read.

    `connectors` maps a store name to an open connector; a missing store, or
    one whose connector raises ConnectorUnavailable, is listed under
    `missing_sources` and never read as empty (connector.md rule 4). A store
    that was read in part is listed there too, and what was read is used.
    `ledger_items` is the folded ledger (one dict per item, current state);
    `decisions` the decision log lines; `meetings` the map's meeting list.
    """
    event = view["event"]
    people = set(_person_ids(event))
    lookback = timedelta(days=lookback_days or DEFAULT_CONFIG["lookback_days"])
    meeting = _meeting(meetings, view["series_id"])
    keywords = [k.lower() for k in (meeting or {}).get("keywords", [])]
    related: dict[str, list[dict]] = {"mail": [], "chat": [], "linear": [], "minutes": [], "docs": []}
    seen, missing = [], []

    def read(store_name: str, query: Query) -> list[dict] | None:
        connector = connectors.get(store_name)
        if connector is None:
            missing.append(store_name)
            return None
        try:
            records = connector.list(query)
        except ConnectorIncomplete as exc:
            missing.append(store_name)
            records = exc.records
        except ConnectorUnavailable:
            missing.append(store_name)
            return None
        seen.append({"store": store_name, "read_at": clock.stamp(now)})
        return records

    seen.append({"store": "calendar", "read_at": clock.stamp(now)})
    for store_name in ("mail", "chat"):
        records = read(store_name, Query(since=now - lookback, person_ids=tuple(sorted(people)),
                                         limit=READ_LIMIT))
        if records:
            related[store_name] = [_record_view(r) for r in records
                                   if _involves(r, people) and clock.parse(r["at"]) >= now - lookback]
    records = read("linear", Query(limit=READ_LIMIT))
    if records and keywords:
        related["linear"] = [_record_view(r) for r in records
                             if any(k in (r["title"] + "\n" + r["body"]["text"]).lower() for k in keywords)]
    records = read("docs", Query(limit=READ_LIMIT))
    if records:
        start = _start(event)
        series = view["series_id"]
        minutes = [r for r in records if r["data"].get("doc_type") == "minutes" and series
                   and r["data"].get("series_id") == series and clock.parse(r["at"]) < start]
        if minutes:
            related["minutes"] = [_record_view(max(minutes, key=lambda r: (r["at"], r["id"])))]
        related["docs"] = [_record_view(r) for r in records
                           if r["data"].get("event_id") == event["id"] and r["data"].get("doc_type") != "minutes"]

    day = _start(event).astimezone(now.tzinfo).date()
    today = now.date()
    decisions_due = [d for d in decisions if "review_on" in d
                     and clock.parse(d["review_on"]).astimezone(now.tzinfo).date() in (today, day)]
    commitments = [i for i in ledger_items if i.get("kind") == "commitment"
                   and i.get("state") not in ("done", "failed") and i.get("counterpart") in people]
    seen.append({"store": "ledger", "read_at": clock.stamp(now)})
    seen.append({"store": "decisions", "read_at": clock.stamp(now)})
    return {
        "v": 1, "event_id": event["id"], "title": event["title"], "start": event["data"]["start"],
        "end": event["data"]["end"], "series_id": view["series_id"], "change": view["change"],
        "organizer": organizer(event), "attendees": event.get("people", {}).get("attendees", []),
        "description": {"role": "data", "text": _description(event)},
        "attachments": [{"title": l.get("title", l["url"]), "url": l["url"]}
                        for l in event.get("links", []) if l["rel"] == "attachment"],
        "event_updated_at": event["updated_at"],
        "meeting": meeting, "related": related, "decisions_due": decisions_due,
        "commitments": commitments, "seen": seen, "missing_sources": missing,
    }


# --------------------------------------------------------------------------
# 4. Skeleton


def _reads(packet: dict, limit: int) -> list[dict]:
    """Linked material, newest first, at most `limit`, one entry per URL."""
    candidates = [(packet["event_updated_at"], a["title"], a["url"]) for a in packet["attachments"]]
    for key in ("docs", "minutes"):
        for record in packet["related"][key]:
            for link in record["links"]:
                if link["rel"] in ("self", "attachment"):
                    candidates.append((record["updated_at"], link.get("title") or record["title"], link["url"]))
    candidates.sort(key=lambda c: clock.parse(c[0]), reverse=True)
    reads, urls = [], set()
    for _, title, url in candidates:
        if url in urls:
            continue
        urls.add(url)
        reads.append({"title": title[:200], "url": url})
        if len(reads) == limit:
            break
    return reads


def skeleton_brief(packet: dict, max_reads: int | None = None) -> dict:
    """A brief with every scripted field filled; `decisions` and the rest are the model's."""
    meeting = packet.get("meeting") or {}
    decider = meeting.get("decider") or packet.get("organizer") or SELF
    return {
        "event_id": packet["event_id"], "title": packet["title"][:200], "start": packet["start"],
        "decisions": [], "decider": decider, "missing_numbers": [], "reversibility": "unknown",
        "reads": _reads(packet, max_reads or DEFAULT_CONFIG["max_reads"]),
        "my_commitments": [i["item_id"] for i in packet["commitments"]][:10],
        "structuring_needed": False,
    }


def packet_stores(packet: dict) -> list[str]:
    return sorted({s["store"] for s in packet["seen"]})


# --------------------------------------------------------------------------
# 5. Brief shape (GT23)


def validate_brief(doc: dict, used_stores: list[str] | None = None) -> list[str]:
    """Errors of an L1 output document; empty means valid.

    brief.schema.json caps reads at three. Beyond the schema: each read is a
    link; every point
    to decide is a fact with a source or an estimate; structuring_needed is
    true exactly when there are three or more points; `seen` names every store
    the brief used (`used_stores` and the stores of its sources); a brief
    exists only for a meeting triaged `prepare`.
    """
    errors = contracts.validate(doc, contracts.load_schema("brief"))
    if errors:
        return errors
    seen = {s["store"] for s in doc["seen"]}
    classes = {row["event_id"]: row["class"] for row in doc["triage"]}
    needed = set(used_stores or ())
    for brief in doc["briefs"]:
        where = brief["event_id"]
        if classes.get(where) != "prepare":
            errors.append(f"{where}: brief for a meeting triaged {classes.get(where, 'nowhere')!r}")
        for read in brief["reads"]:
            if not read["url"].startswith("https://"):
                errors.append(f"{where}: read {read['title']!r} has no link")
        for point in brief["decisions"]:
            if point["basis"] == "fact" and not point.get("sources"):
                errors.append(f"{where}: fact {point['point']!r} has no source")
            needed.update(source.split(":", 1)[0] for source in point.get("sources", []))
        if brief["structuring_needed"] != (len(brief["decisions"]) >= 3):
            errors.append(f"{where}: structuring_needed must be {len(brief['decisions']) >= 3}")
    for store_name in sorted(needed - seen):
        errors.append(f"seen lacks {store_name}")
    return errors


# --------------------------------------------------------------------------
# 6. When to tell the owner


def _state_hash(facts: dict, cls: str) -> str:
    return notices.state_hash({"facts": facts, "class": cls})


def _queued_state(entry: dict, saved: list[dict]) -> tuple[dict, str] | None:
    """The facts and the class that a queued notice states.

    A queue line holds only their hash. `saved` are the facts that runs saved for the meeting; the ones with
    that hash are those of the notice. None when no run saved them, for example for another loop.
    """
    return next(((facts, cls) for facts in saved for cls in CLASS_JA
                 if _state_hash(facts, cls) == entry["state_hash"]), None)


def moved_notice(entry: dict, view: dict, saved: list[dict], now: datetime) -> dict | None:
    """What to tell instead of a queued notice whose meeting starts at another time now.

    `view` is the meeting as it is now, classified and triaged as a run would do it, so the next run finds
    its state told. None when the meeting is still at the queued time, or when that time is not known.
    `line` is None when the owner was last told the state of now: the move was undone.
    """
    state = _queued_state(entry, saved)
    if state is None or clock.parse(state[0]["start"]) == _start(view["event"]):
        return None
    queued_facts, queued_cls = state
    key, facts = entry["subject_key"], view["facts"]
    # A run never tells a no_brief meeting. The owner was to hear of this one, so it keeps its class.
    cls = view["class"] if view["class"] in CLASS_JA else queued_cls
    line = None
    if all(notices.should_notify(key, _state_hash(facts, known)) for known in CLASS_JA):
        line = _line(view, cls, now, queued_facts if key in _notified_keys() else None)
    return {"event_id": view["event_id"], "facts": facts, "state_hash": _state_hash(facts, cls), "line": line}


def _subject_key(event_id: str) -> str:
    return f"l1:{event_id}".lower()[:120]


def _notified_keys() -> set[str]:
    return {line["subject_key"] for line in store.read_all("notices")}


def _was_told(key: str, digest: str) -> bool:
    """Whether the owner ever heard this state. For a meeting only the last state counts, because it can return."""
    return any((line["subject_key"], line["state_hash"]) == (key, digest) for line in store.read_all("notices"))


def _queued() -> dict[str, str]:
    """The state that the queue will tell about each subject: the last one that waits in it."""
    return {q["subject_key"]: q["state_hash"] for q in notices.pending()}


def _line(view: dict, cls: str, now: datetime, changed_from: dict | None, new: bool = False) -> str:
    """The line about one meeting. `changed_from` are its earlier facts when the owner was told about it before."""
    start = _start(view["event"]).astimezone(now.tzinfo)
    day_word = "明日" if start.date() == now.date() + timedelta(days=1) else start.strftime("%m/%d")
    when = start.strftime("%H:%M") if start.date() == now.date() else f"{day_word} {start:%H:%M}"
    if changed_from is not None:
        fields = changed_fields(changed_from, view["facts"]) if changed_from else []
        what = "、".join(FIELD_JA[f] for f in fields) or "内容"
        line = f"{when} {view['title']}: {what}が変わりました（{CLASS_JA[cls]}）"
    elif new:
        line = f"{when} {view['title']} が新しく入りました（{CLASS_JA[cls]}）"
    else:
        line = f"{when} {view['title']}: {CLASS_JA[cls]}（{WHY_JA[view.get('why', view['change'])]}）"
    return line[:300]


def notify_plan(views: list[dict], now: datetime, config: dict | None = None,
                previous_facts: dict | None = None, watch_until: datetime | None = None,
                covered_at: datetime | None = None, missing_days: Collection[date] = ()) -> list[dict]:
    """Notices this run should give, each at most once per meeting state (GT03).

    `views` are classified and triaged (they carry `class`). Rules: a meeting
    of the next working day is told by the first run after the batch time or
    on a day off; when no run told about today in advance, the first run of
    today tells every meeting that is left; a meeting of today that appeared
    or changed after that is told once it starts within
    `immediate_within_minutes`; a meeting already told whose facts changed is
    told at once with only what changed. A state is skipped when the owner
    knows it or will hear it from the queue: the last state that waits there
    counts, else the last one told. A meeting that waits there in another
    state is planned at once, also when it returned to the state already told,
    because `record_plan` must take that notice back. A meeting the owner heard
    of, with the same facts, is not told only because it cannot be compared any
    more. Each set of `missing_days` is told once. `covered_at` is the time
    of the last run that told about the whole day, None when there was none. In
    the watch period an empty plan becomes one "変化なし" line that is shown
    but not recorded.
    """
    config = {**DEFAULT_CONFIG, **(config or {})}
    previous_facts = previous_facts or {}
    told, queued = _notified_keys(), _queued()
    plan = []
    for view in views:
        cls = view.get("class") or triage_class(view)
        if cls == "no_brief":
            continue
        start = _start(view["event"]).astimezone(now.tzinfo)
        if start <= now:
            continue
        key = _subject_key(view["event_id"])
        digest = _state_hash(view["facts"], cls)
        known = queued[key] == digest if key in queued else not notices.should_notify(key, digest)
        if known or view["change"] == "unknown" and (key in told or key in queued) \
                and previous_facts.get(view["event_id"]) == view["facts"]:
            continue
        if start.date() > now.date():
            if not is_evening_run(now, start.date(), config["batch_at"]):
                continue
            channel = "evening"
        elif key in told or key in queued or covered_at is None:
            channel = "immediate"
        elif (start - now <= timedelta(minutes=config["immediate_within_minutes"])
              and clock.parse(view["event"]["updated_at"]) > covered_at):
            channel = "immediate"
        else:
            continue
        line = _line(view, cls, now, previous_facts.get(view["event_id"], {}) if key in told else None,
                     new=channel == "immediate" and covered_at is not None and key not in queued)
        plan.append({"subject_key": key, "state_hash": digest, "channel": channel, "line": line,
                     "event_id": view["event_id"], "record": True})
    if missing_days:
        digest = notices.state_hash([day.isoformat() for day in missing_days])
        if queued.get(MISSING_KEY) != digest and not _was_told(MISSING_KEY, digest):
            line = MISSING_JA.format("、".join(f"{day:%m/%d}" for day in missing_days))
            plan.append({"subject_key": MISSING_KEY, "state_hash": digest, "channel": "immediate", "line": line,
                         "event_id": None, "record": True})
    if not plan and watch_until is not None and now < watch_until:
        plan.append({"subject_key": "l1:watch", "state_hash": notices.state_hash({"at": clock.stamp(now)}),
                     "channel": "immediate", "line": "L1: 変化なし", "event_id": None, "record": False})
    return plan


def record_plan(plan: list[dict], open_session: bool) -> list[dict]:
    """Give each planned notice once: claim it when a session is open, else queue it.

    A flush shows only the last state that waits for a meeting. When nothing is
    queued after the states that wait, they are dropped here, because they are
    no longer true. Returns the notices of the plan that this call gave. Show
    no other: the owner knows the rest, from another session with the same plan
    or from before the meeting moved and came back (GT03).
    """
    given, waiting = [], notices.pending()
    for notice in plan:
        if not notice["record"]:
            continue
        key, digest = notice["subject_key"], notice["state_hash"]
        facts = (LOOP, key, digest, notice["channel"], notice["line"])
        if not open_session and notices.should_notify(key, digest):
            notices.enqueue(*facts, {"kind": "event_upcoming", "ref": notice["event_id"]} if notice["event_id"]
                            else {"kind": "always"})
            given.append(notice)
            continue
        for entry in waiting:
            if entry["subject_key"] == key and entry["state_hash"] != digest:
                notices.mark_flushed(entry, dropped_reason="superseded")
        if open_session and notices.claim(*facts):
            given.append(notice)
    return given
