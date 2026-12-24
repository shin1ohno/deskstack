"""Harness connector: records the harness read through its own MCP connectors (contracts/connector.md).

Three parts:

1. Normalizers: one pure function per source tool, from the tool's answer to a `Page` of records.
2. The stage: what one run read, under DESKSTACK_HOME/stage. `deskstack ingest` writes it.
3. `HarnessConnector`: `list` and `get` over the stage.

    stage/lock                    serializes writers
    stage/runs/<run>/run.json     deadline, holder and end of the run
    stage/runs/<run>/pages/       one file per tool answer: how far it got, subjects, people, times, links
    stage/runs/<run>/bodies/      the texts of the same answers

`bodies/` is deleted when the run ends. After a kill, the start of the next run deletes it. The rest is
deleted INDEX_DAYS after the run last wrote. Text from a source is data: it is stored, never interpreted,
and never part of an error message.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from email.utils import parseaddr
from functools import cached_property
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from deskstack import clock, contracts, people, store as state
from deskstack.connectors.base import (STORES, ConnectorIncomplete, ConnectorUnavailable, Query,
                                       ReadOnlyConnector)

INDEX_DAYS = 14
MAX_BODY = 100_000      # record.schema.json body.text
MAX_TITLE = 200
MAX_DISPLAY = 80
MAX_PEOPLE = 1000
MAX_FILE = 50_000_000   # bytes of a saved answer
SELF = "p-self"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
FAIL_REASONS = ("not_connected", "tool_error", "unreadable", "timed_out")
MESSAGE_STORES = ("mail", "chat")  # a message never changes, so an earlier run's index stays true


class Unreadable(Exception):
    """The answer is not what this tool returns."""


class RunClosed(Exception):
    """The run was never opened, has ended or is past its deadline."""


@dataclass(frozen=True)
class Reader:
    """What a normalizer may know besides the answer: the time, and who is who."""
    now: datetime
    people: dict[str, dict] = field(default_factory=dict)  # address -> entry of the people map
    self_ids: frozenset[str] = frozenset()                 # the owner's addresses and account ids


@dataclass(frozen=True)
class Page:
    """One tool answer. `token` and `next` chain the pages of one read."""
    records: list[dict]
    token: str | None = None                    # the page that was asked for; None is the first
    next: str | None = None                     # the page that follows, when there is one
    range: tuple[datetime, datetime] | None = None  # the period read without a filter; None covers nothing
    unread: tuple[tuple[str, int | None], ...] = ()  # threads the answer names but does not return in full
    fetched: tuple[str, int] | None = None      # the thread a detail read returned; both with a message count
    omitted: bool = False                       # the source says that it left something out


# --------------------------------------------------------------------------
# 1. Normalizers


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]


def _text(value, limit: int) -> str:
    """`value` as storable text. A lone surrogate, which JSON allows, would break every later write."""
    return value[:limit].encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else ""


def _line(value, limit: int) -> str:
    return _text(" ".join(value.split()) if isinstance(value, str) else "", limit)


def _source_id(row: dict) -> str:
    value = row["id"]
    if not isinstance(value, str) or not 0 < len(value) <= 1024:
        raise Unreadable
    return value


def _rows(answer, key: str, envelope: frozenset[str]) -> list[dict]:
    """The list under `key`. Without it the answer is empty only when it is `{}` or a known envelope."""
    if not isinstance(answer, dict) or "error" in answer or "errors" in answer:
        raise Unreadable
    if key not in answer:
        if answer and not answer.keys() & envelope:
            raise Unreadable
        return []
    rows = answer[key]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise Unreadable
    return rows


def _unfiltered(args: dict, neutral: frozenset[str]) -> bool:
    """Whether every argument that is set is known not to narrow the answer."""
    return all(name in neutral or value in (None, "", [], {}) for name, value in args.items())


def _zone(name, fallback: tzinfo) -> tzinfo:
    try:
        return ZoneInfo(name) if name else fallback
    except (KeyError, ValueError, OSError, TypeError):
        return fallback


def _moment(value: str, zone: tzinfo) -> datetime:
    parsed = clock.read_iso(value)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)).astimezone(zone)


def _links(*candidates: tuple[str, object, object]) -> list[dict]:
    """(rel, url, title) triples as links. Anything that is not one https URL is left out."""
    links = []
    for rel, url, title in candidates:
        if isinstance(url, str) and len(url) <= 4000 and re.fullmatch(r"https://[^/\s]+(/\S*)?", url):
            links.append({"rel": rel, "url": url, **({"title": _line(title, MAX_TITLE)} if title else {})})
    return links[:20]


def _body(text, whole: bool = True) -> dict:
    kept = _text(text, MAX_BODY)
    cut = isinstance(text, str) and len(text) > MAX_BODY
    return {"role": "data", "text": kept, **({} if whole and not cut else {"truncated": True})}


def _person(reader: Reader, account: str, name=None, is_self: bool = False) -> dict:
    """A person by address or account id. Someone outside the people map gets a stable hashed id."""
    account = account.strip().lower()
    known = reader.people.get(account, {})
    if is_self or account in reader.self_ids:
        person_id = SELF
    else:
        person_id = known.get("person_id") or "p-" + _hash(account)
    display = known.get("display") or _line(name, MAX_DISPLAY) or _line(account, MAX_DISPLAY)
    person = {"person_id": person_id, "display": display}
    if re.fullmatch(r"[^@\s]+@[^@\s]+", account) and len(account) <= 320:
        person["address"] = account
    return person


def _record(store: str, kind: str, source_id: str, title, at: datetime, updated: datetime, **parts) -> dict:
    return {"v": 1, "id": f"{store}:{_hash(source_id)}", "source_id": source_id, "store": store, "kind": kind,
            "title": _line(title, MAX_TITLE), "at": clock.stamp(at), "updated_at": clock.stamp(updated), **parts}


RESPONSES = {"accepted": "accepted", "declined": "declined", "tentative": "tentative",
             "needsAction": "needs_action"}


def _is_calendar(address: str) -> bool:
    """Rooms and shared calendars have an address like a person's."""
    return address.lower().endswith(".calendar.google.com")


def _slot(slot: dict, zone: tzinfo) -> datetime:
    if "dateTime" in slot:
        return _moment(slot["dateTime"], _zone(slot.get("timeZone"), zone)).astimezone(zone)
    return _moment(slot["date"], zone)


def _event(row: dict, zone: tzinfo, reader: Reader) -> dict:
    source_id = _source_id(row)
    start, end = _slot(row["start"], zone), _slot(row["end"], zone)
    organizer = row.get("organizer") or {}
    host = (organizer.get("email") or "").lower()
    attendees, response = [], None
    for guest in row.get("attendees") or []:
        address = guest.get("email") or ""
        if guest.get("resource") or _is_calendar(address):
            continue
        entry = {"person": _person(reader, address or guest.get("displayName") or "", guest.get("displayName"),
                                   bool(guest.get("self"))),
                 "response": RESPONSES.get(guest.get("responseStatus"), "needs_action")}
        if guest.get("organizer") or (host and address.lower() == host):
            entry["organizer"] = True
        if entry["person"]["person_id"] == SELF:
            response = entry["response"]
        attendees.append(entry)
    if host and not organizer.get("self") and not _is_calendar(host) \
            and not any(a.get("organizer") for a in attendees):
        attendees.append({"person": _person(reader, host, organizer.get("displayName")),
                          "response": "accepted", "organizer": True})
    data = {"start": clock.stamp(start), "end": clock.stamp(end),
            "self_response": response or ("accepted" if organizer.get("self") else "needs_action"),
            "self_only": not row.get("attendeesOmitted") and all(a["person"]["person_id"] == SELF for a in attendees),
            "description": _text(row.get("description"), MAX_BODY),
            "status": "cancelled" if row.get("status") == "cancelled" else "confirmed"}
    if "date" in row["start"]:
        data["all_day"] = True
    if row.get("recurringEventId"):
        # "This and following" edits continue a series under <id>_R<start>. It is still the same meeting.
        data["series_id"] = "s-" + _hash(re.sub(r"_R\d{8}(T\d{6}Z?)?$", "", row["recurringEventId"]))
    files = [("attachment", f.get("fileUrl") or f.get("url"), f.get("title")) for f in row.get("attachments") or []]
    updated = row.get("updated") or row.get("created")
    return _record("calendar", "event", source_id, row.get("summary"), start,
                   _moment(updated, zone) if updated else start,
                   people={"attendees": attendees[:MAX_PEOPLE]},
                   links=_links(("self", row.get("htmlLink"), None), *files),
                   body=_body(row.get("description")), data=data)


CALENDAR_NEUTRAL = frozenset({"calendarId", "startTime", "endTime", "timeZone", "orderBy", "pageSize", "pageToken"})


def calendar_events(answer, args: dict, reader: Reader) -> Page:
    """Google Calendar `list_events`. An empty period has no `events` key."""
    rows = _rows(answer, "events", frozenset({"accessRole", "summary", "timeZone", "updated", "nextPageToken"}))
    zone = _zone(answer.get("timeZone") or args.get("timeZone"), reader.now.tzinfo)
    since = _moment(args["startTime"], zone) if args.get("startTime") else reader.now
    until = _moment(args["endTime"], zone) if args.get("endTime") else since + timedelta(days=7)
    # A cancelled occurrence may come without its times. There is no meeting to report then.
    records = [_event(row, zone, reader) for row in rows if row.get("status") != "cancelled" or "start" in row]
    own = str(args.get("calendarId") or "primary").lower() in reader.self_ids | {"primary"}
    covers = own and since < until and _unfiltered(args, CALENDAR_NEUTRAL)
    return Page(records, args.get("pageToken") or None, answer.get("nextPageToken") or None,
                (since, until) if covers else None)


MACHINE_LABELS = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_UPDATES"}
MACHINE_SENDER = re.compile(r"(no-?reply|do-?not-?reply|notifications?|mailer-daemon|postmaster|bounces?|"
                            r"alerts?|newsletter)([+._-].*)?")


def _message(row: dict, thread: dict, reader: Reader) -> dict:
    source_id, zone = _source_id(row), reader.now.tzinfo
    url = row.get("viewUrl") or thread.get("viewUrl")
    # The link names the account it opens in, which is the owner's address.
    owner = {a.lower() for a in parse_qs(urlsplit(url or "").query).get("authuser", []) if "@" in a}
    reader = Reader(reader.now, reader.people, reader.self_ids | owner)
    names = {n["emailAddress"].lower(): n.get("displayName") for n in row.get("addressDisplayNames") or []
             if n.get("emailAddress")}

    def person(value: str) -> dict:
        name, address = parseaddr(value)
        address = address or value
        return _person(reader, address, name or names.get(address.lower()))

    sender = person(row["sender"])
    to = [person(v) for v in row.get("toRecipients") or []]
    cc = [person(v) for v in row.get("ccRecipients") or []]
    labels = set(row.get("labelIds") or [])
    # Anyone can write the owner's address into From. Only Gmail sets the label.
    sent = "SENT" in labels if isinstance(row.get("labelIds"), list) else sender["person_id"] == SELF
    at = _moment(row["date"], zone)
    local = sender.get("address", "").split("@")[0]
    data = {"thread_id": "t-" + _hash(row.get("threadId") or _source_id(thread)),
            "sent_by_self": sent,
            "direct_to_self": any(p["person_id"] == SELF for p in to),
            "automated": bool(labels & MACHINE_LABELS or MACHINE_SENDER.fullmatch(local))}
    files = _links(*(("attachment", url, f.get("filename")) for f in row.get("attachments") or []))
    if files:
        data["attachments"] = files
    body = _body(row["plaintextBody"]) if "plaintextBody" in row else _body(row.get("snippet"), whole=False)
    return _record("mail", "message", source_id, row.get("subject"), at, at,
                   people={"from": sender, "to": to[:MAX_PEOPLE], "cc": cc[:MAX_PEOPLE]},
                   links=_links(("self", url, None)), body=body, data=data)


def _messages(thread: dict, reader: Reader) -> tuple[list[dict], bool]:
    """The records of one thread, and whether every message the answer returned could be dated."""
    rows = [m for m in thread.get("messages") or [] if "DRAFT" not in (m.get("labelIds") or [])]
    dated = [m for m in rows if m.get("date")]
    return [_message(m, thread, reader) for m in dated], len(dated) == len(rows)


MAIL_NEUTRAL = frozenset({"query", "view", "includeTrash", "pageSize", "pageToken"})
_DAY = re.compile(r"(after|newer|before|older):\"?(\d{4})[/-](\d{1,2})[/-](\d{1,2})\"?")
_SECONDS = re.compile(r"(after|newer|before|older):(\d{9,11})")
_AGE = re.compile(r"(newer_than|older_than):(\d{1,5})([hdmy])")
_UNIT = {"h": timedelta(hours=1), "d": timedelta(days=1), "m": timedelta(days=30), "y": timedelta(days=365)}
_ALL_MAIL = frozenset({"AND", "in:anywhere", "-in:spam", "-in:trash"})


def _mail_period(query: str, now: datetime) -> tuple[datetime, datetime] | None:
    """The period a Gmail query covers in full: from the epoch until now where it names no bound.

    None when a term is neither a date nor in `_ALL_MAIL`. Any other term leaves mail of the period out.
    """
    since, until = EPOCH, now
    for term in query.split():
        if match := _DAY.fullmatch(term):
            at = datetime(*map(int, match.groups()[1:]), tzinfo=now.tzinfo)
        elif match := _SECONDS.fullmatch(term):
            at = datetime.fromtimestamp(int(match[2]), now.tzinfo)
        elif match := _AGE.fullmatch(term):
            at = now - int(match[2]) * _UNIT[match[3]]
        elif term in _ALL_MAIL:
            continue
        else:
            return None
        if match[1].startswith(("after", "newer")):
            since = max(since, at)
        else:
            until = min(until, at)
    return (since, until) if since < until else None


def mail_search(answer, args: dict, reader: Reader) -> Page:
    """Gmail `search_threads`. It returns at most five messages of a thread, and never a full text."""
    rows = _rows(answer, "threads", frozenset({"resultCountEstimate", "nextPageToken", "omittedContent"}))
    records, unread = [], []
    for thread in rows:
        found, dated = _messages(thread, reader)
        records += found
        count = thread.get("messageCount")
        if not dated or thread.get("omittedContent") or len(thread.get("messages") or []) < (count or 1):
            unread.append((_hash(_source_id(thread)), count))
    period = _mail_period(str(args.get("query") or ""), reader.now) if _unfiltered(args, MAIL_NEUTRAL) else None
    return Page(records, args.get("pageToken") or None, answer.get("nextPageToken") or None,
                period, tuple(unread), omitted=bool(answer.get("omittedContent")))


def mail_thread(answer, args: dict, reader: Reader) -> Page:
    """Gmail `get_thread`: every message of one thread, with its text."""
    rows = _rows(answer, "messages", frozenset({"id"}))
    records, dated = _messages(answer, reader)
    if not rows or not dated:
        raise Unreadable
    count = answer.get("messageCount") or len(rows)
    return Page(records, fetched=(_hash(_source_id(answer)), count),
                omitted=bool(answer.get("omittedContent")) or count > len(rows))


# Workflow state names are free text. These are Linear's defaults. The closing time decides any other name.
STATES = {"in progress": "in_progress", "in review": "in_progress", "started": "in_progress",
          "done": "done", "completed": "done",
          "canceled": "cancelled", "cancelled": "cancelled", "duplicate": "cancelled"}


def _issue(row: dict, mine: bool, whole: bool, reader: Reader) -> dict:
    zone = reader.now.tzinfo
    status = row.get("status")
    status = status.get("name") if isinstance(status, dict) else status
    updated = _moment(row["updatedAt"], zone)
    assignee, creator = row.get("assignee") or {}, row.get("creator") or {}
    unnamed = "cancelled" if row.get("canceledAt") else "done" if row.get("completedAt") else "open"
    data = {"key": row["identifier"], "state": STATES.get(str(status).lower(), unnamed),
            "assignee_is_self": bool(assignee) and (mine or str(assignee.get("id")).lower() in reader.self_ids)}
    closed = row.get("completedAt") or row.get("canceledAt")
    if closed:
        data["closed_at"] = clock.stamp(_moment(closed, zone))
    group = {"from": _person(reader, str(creator["id"]), creator.get("name"))} if creator.get("id") else {}
    return _record("linear", "issue", _source_id(row), row["title"],
                   _moment(row["createdAt"], zone) if row.get("createdAt") else updated, updated,
                   people=group, links=_links(("self", row.get("url"), None)),
                   body=_body(row.get("description"), whole=whole and "description" in row), data=data)


LINEAR_NEUTRAL = frozenset({"view", "archiveMode", "orderBy", "orderDirection", "select", "limit", "skip"})


def linear_issues(answer, args: dict, reader: Reader) -> Page:
    """Linear `ListIssues`. Only the view of all issues and the owner's assigned issues cover a period."""
    rows = _rows(answer, "issues", frozenset({"page", "totalCount", "generatedFilter"}))
    view = args.get("view") or {}
    accounts = {i for i in reader.self_ids if "@" not in i}
    # Without a known account id the view is taken for the owner's: a loop asks for no other person's.
    mine = (view.get("type") == "User" and view.get("facet") == "assigned"
            and (not accounts or str(view.get("userId")).lower() in accounts))
    covers = ((mine or view.get("type") == "All") and args.get("archiveMode") in (None, "active", "all")
              and _unfiltered(args, LINEAR_NEUTRAL))
    whole = (args.get("select") or {}).get("description", True) is True  # else a window or a grep of the text
    page = answer.get("page") or {}
    offset = page.get("offset", args.get("skip") or 0)
    end = offset + page.get("count", len(rows))
    more = page.get("hasMore") or end < answer.get("totalCount", 0)
    return Page([_issue(row, mine, whole, reader) for row in rows if not row.get("trashed")],
                str(offset) if offset else None, str(end) if more else None, (EPOCH, reader.now) if covers else None)


# Tool name -> (store, normalizer). Only tools whose real answers were seen. The Slack connector was signed
# out then, so chat has no entry and stays unavailable.
TOOLS = {
    "mcp__claude_ai_Google_Calendar__list_events": ("calendar", calendar_events),
    "mcp__claude_ai_Gmail__search_threads": ("mail", mail_search),
    "mcp__claude_ai_Gmail__get_thread": ("mail", mail_thread),
    "mcp__claude_ai_Linear__ListIssues": ("linear", linear_issues),
}
PAGING_ARGS = frozenset({"pageToken", "pageSize", "skip", "limit"})


# --------------------------------------------------------------------------
# From a hook event to a page


SAVED_TO = re.compile(r"saved to:?\s*(/\S+)")


def _saved_answer(note: str, transcript: str | None) -> str:
    """The text of an answer the harness replaced by a note, read only from this session's own folder."""
    match = SAVED_TO.search(note)
    if not match or not transcript:
        raise Unreadable
    folder = Path(transcript).with_suffix("").resolve()
    path = Path(match.group(1).rstrip(".,")).resolve()
    if not path.is_relative_to(folder) or not path.is_file() or path.stat().st_size > MAX_FILE:
        raise Unreadable
    return path.read_text(encoding="utf-8")


def _answer(response, transcript: str | None):
    """The JSON value a tool answered: given as text, as text parts, or as a note that names a file."""
    if isinstance(response, dict) and isinstance(response.get("content"), list):
        response = response["content"]
    if isinstance(response, list):
        response = "".join(part["text"] for part in response if part.get("type") == "text")
    if not isinstance(response, str):
        return response
    try:
        value = json.loads(response)
    except ValueError:
        return _answer(_saved_answer(response, transcript), None)
    return _answer(value, None) if isinstance(value, list) else value


def read_event(event: dict, reader: Reader,
               transcript: str | None = None) -> tuple[str, str, Page, str | None]:
    """(store, read key, page, failure reason) of one hook event. KeyError when the tool is not a known read.

    The page of a failure is empty. It names the page that was asked for, so that a retry can repair it.
    """
    store, normalize = TOOLS[event["tool_name"]]
    args = event.get("tool_input") or {}
    asked = {k: v for k, v in args.items() if k not in PAGING_ARGS}
    key = _hash(json.dumps([event["tool_name"], asked], sort_keys=True))
    failure = Page([], str(args.get("pageToken") or args.get("skip") or "") or None)
    if event.get("hook_event_name") == "PostToolUseFailure":
        return store, key, failure, "tool_error"
    try:
        page = normalize(_answer(event.get("tool_response"), transcript), args, reader)
        schema = contracts.load_schema("record")
        if any(contracts.validate(record, schema) for record in page.records):
            raise Unreadable
    except (Unreadable, KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError, RecursionError):
        # The boundary: whatever is wrong with an answer, the source counts as not read.
        return store, key, failure, "unreadable"
    return store, key, page, None


# --------------------------------------------------------------------------
# 2. The stage


def _stage() -> Path:
    root = state.home() / "stage"
    for folder in (root, root / "runs"):
        folder.mkdir(mode=0o700, exist_ok=True)
        folder.chmod(0o700)
    return root


@contextmanager
def _locked():
    fd = os.open(_stage() / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(path: Path, value) -> None:
    """Write a file of mode 0600 in one step, so that a reader never sees a part of it."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    temp = path.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    # ASCII escapes keep any text writable, whatever the source sent.
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as handle:
        json.dump(value, handle, separators=(",", ":"))
    os.replace(temp, path)


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _run_dir(run: int) -> Path:
    return _stage() / "runs" / str(run)


def _runs() -> list[int]:
    """Every run on the stage, newest first."""
    return sorted((int(p.name) for p in (_stage() / "runs").iterdir() if p.name.isdecimal()), reverse=True)


def _run_state(run: int) -> dict | None:
    try:
        return _read(_run_dir(run) / "run.json")
    except (FileNotFoundError, ValueError):
        return None


def _exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _open(run_state: dict | None, now: datetime) -> bool:
    """A run is open until it ends, passes its deadline or loses its holder process."""
    return (run_state is not None and not run_state["ended"] and now < clock.parse(run_state["expires_at"])
            and (run_state["pid"] is None or _exists(run_state["pid"])))


def _close(run: int, run_state: dict) -> None:
    """Refuse further writes first, then delete the bodies. A second call finishes what a crash left."""
    if not run_state["ended"]:
        _write(_run_dir(run) / "run.json", {**run_state, "ended": True})
    bodies = _run_dir(run) / "bodies"
    if bodies.exists():
        shutil.rmtree(bodies)


def _sweep(now: datetime) -> None:
    for run in _runs():
        run_state = _run_state(run)
        if run_state is None or clock.parse(run_state["written_at"]) <= now - timedelta(days=INDEX_DAYS):
            shutil.rmtree(_run_dir(run))
        elif not _open(run_state, now):
            _close(run, run_state)


def begin(run: int, expires_at: datetime, pid: int | None = None) -> None:
    """Open a run, or move the deadline of an open one. Deletes what earlier runs left behind."""
    now = clock.now()
    with _locked():
        _sweep(now)
        run_state = _run_state(run)
        if run_state is not None and run_state["ended"]:
            raise RunClosed(run)
        if run_state is not None and pid is None:
            pid = run_state["pid"]
        _run_dir(run).mkdir(mode=0o700, exist_ok=True)
        _run_dir(run).chmod(0o700)
        _write(_run_dir(run) / "run.json", {"expires_at": clock.stamp(expires_at), "pid": pid, "ended": False,
                                            "written_at": clock.stamp(now)})


def end(run: int) -> None:
    """Delete the bodies of a run and refuse further writes to it."""
    with _locked():
        run_state = _run_state(run)
        if run_state is not None:
            _close(run, run_state)


def _index(record: dict) -> dict:
    """The part of a record that outlives its run: no body and no description."""
    data = {k: v for k, v in record["data"].items() if k != "description"}
    return {**record, "body": {"role": "data", "text": "", "truncated": True}, "data": data}


def save(run: int, store: str, key: str, page: Page, failed: str | None = None,
         read_at: datetime | None = None) -> None:
    """Add one tool answer, or one failure, to an open run. `read_at` is the time its normalizer used."""
    now = clock.now()
    with _locked():
        run_state = _run_state(run)
        if not _open(run_state, now):
            raise RunClosed(run)
        folder = _run_dir(run)
        number = max((int(p.stem) for p in folder.glob("pages/*.json")), default=0) + 1
        # The page file goes last: a crash before it leaves only a body file, which `end` and `begin` delete.
        _write(folder / "bodies" / f"{number}.json",
               {r["id"]: {"body": r["body"], "description": r["data"].get("description")} for r in page.records})
        _write(folder / "pages" / f"{number}.json", {
            "store": store, "read": key, "failed": failed, "read_at": clock.stamp(read_at or now), "token": page.token,
            "next": page.next, "range": [clock.stamp(t) for t in page.range] if page.range else None,
            "unread": page.unread, "fetched": page.fetched, "omitted": page.omitted,
            "cut": any(len(r["body"]["text"]) >= MAX_BODY for r in page.records),
            "records": [_index(r) for r in page.records]})
        _write(folder / "run.json", {**run_state, "written_at": clock.stamp(now)})


def _pages(run: int, store: str | None = None) -> list[dict]:
    """The answers of one run in the order they were saved, with their texts while the run keeps them."""
    folder, pages = _run_dir(run), []
    for path in sorted(folder.glob("pages/*.json"), key=lambda p: int(p.stem)):
        try:
            page = _read(path)
        except FileNotFoundError:
            continue  # its 14 days ended while this run was being read
        if store is not None and page["store"] != store:
            continue
        try:
            bodies = _read(folder / "bodies" / path.name)
        except FileNotFoundError:
            bodies = {}
        for record in page["records"]:
            kept = bodies.get(record["id"])
            if kept:
                record["body"] = kept["body"]
                if kept["description"] is not None:
                    record["data"]["description"] = kept["description"]
        pages.append({**page, "number": int(path.stem)})
    return pages


ANY_READ = "*"  # the read key of a failure that names a store and no call


Period = tuple[datetime, datetime]


def _merge(periods: list[Period]) -> list[Period]:
    """The same time as periods in order that neither overlap nor touch."""
    merged: list[Period] = []
    for since, until in sorted(periods):
        if merged and since <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], until))
        else:
            merged.append((since, until))
    return merged


@dataclass(frozen=True)
class Fold:
    """What one run knows about one store."""
    batch: dict                 # batch.schema.json
    records: dict[str, dict]    # by id
    periods: list[Period]       # covered in full, merged. Empty unless every read reached its end
    horizon: datetime | None    # the time of the reads that cover them: nothing later can have been seen


def _whole_threads(pages: list[dict]) -> bool:
    """Whether every thread a search left out was read after that search, or had not grown since."""
    fetched = [(page["number"], *page["fetched"]) for page in pages if page["fetched"]]
    return all(any(thread == left_out and (number > page["number"] or count == listed)
                   for number, thread, count in fetched)
               for page in pages for left_out, listed in page["unread"])


def _reads(pages: list[dict]) -> dict[str, dict]:
    """The reads that pages belong to: read key -> {"pages": [...], "next": token, "failed": {token: reason}}.

    Pages with one read key are one read: a first page starts it again, and the page its last page asked
    for continues it. A failure stays on the read until the same page succeeds or the read starts again.
    """
    reads: dict[str, dict] = {}
    for page in pages:
        token = page["token"]
        if page["failed"]:
            read = reads.setdefault(page["read"], {"pages": [], "next": None, "failed": {}})
            read["failed"][token] = page["failed"]
            continue
        reads.pop(ANY_READ, None)
        if token is None:
            reads[page["read"]] = {"pages": [page], "next": page["next"], "failed": {}}
            continue
        # Without a first page the read stays incomplete, whatever follows.
        read = reads.setdefault(page["read"], {"pages": [], "next": token, "failed": {None: "more_pages"}})
        read["failed"].pop(token, None)
        if read["next"] == token or not read["pages"]:
            read["next"] = page["next"]
        read["pages"].append(page)
    return reads


def _fold(run: int, store: str, pages: list[dict]) -> Fold | None:
    """What the saved answers of one run say about one store, or None when nobody read it.

    The store is complete when every read reached its last page without a failure, a read covered a period,
    and nothing was left out. When no read succeeded, the store failed.
    """
    reads = _reads(pages)
    if not reads:
        return None
    good = [read["pages"] for read in reads.values() if read["pages"]]
    used = sorted((page for read in good for page in read), key=lambda page: page["number"])
    records: dict[str, dict] = {}
    for record in (record for page in used for record in page["records"]):
        before = records.get(record["id"])
        if before and record["body"].get("truncated") and not before["body"].get("truncated"):
            record = {**record, "body": before["body"]}
        records[record["id"]] = record
    covering = [read[0] for read in good if read[0]["range"]]
    periods = _merge([tuple(map(clock.parse, page["range"])) for page in covering])
    read_at = (used or pages)[-1]["read_at"]
    batch = {"v": 1, "run": run, "store": store, "read_at": read_at, "status": "complete", "count": len(records),
             "range": {"since": clock.stamp(periods[0][0]) if periods else read_at,
                       "until": clock.stamp(periods[0][1]) if periods else read_at}}
    if not good:
        batch.update(status="failed", reason=next(iter(next(iter(reads.values()))["failed"].values())))
    elif (not periods or any(read["next"] or read["failed"] for read in reads.values())
          or any(page["omitted"] for page in used) or not _whole_threads(used)):
        batch.update(status="truncated", reason="more_pages")
        periods = []
    elif any(page["cut"] for page in used):
        batch.update(status="truncated", reason="body_cut")
    return Fold(batch, records, periods, min((clock.parse(page["read_at"]) for page in covering), default=None))


@dataclass(frozen=True)
class CalendarRead:
    """The time for which a run knows every meeting. An event that may not be read hides only its own read."""
    periods: list[Period]  # merged

    def covers(self, since: datetime, until: datetime) -> bool:
        return any(start <= since and until <= end for start, end in self.periods)

    def missing_days(self, days: Iterable[date], zone: tzinfo) -> list[date]:
        """Those of `days` that were not read in full, by what was covered: a stopped call may leave no record."""
        return [day for day in days if not self.covers(
            *(datetime.combine(d, time(), zone) for d in (day, day + timedelta(days=1))))]


def calendar_read() -> CalendarRead:
    """What the run that the calendar connector serves covered, each read judged alone.

    The batch of a store is incomplete as soon as one of its reads is. Here a read counts when it reached its
    own last page without a failure and nothing was left out of it.
    """
    pages = next(filter(None, (_pages(run, "calendar") for run in _served())), [])
    whole = [read["pages"] for read in _reads(pages).values() if read["pages"] and not read["next"] and not read["failed"]]
    return CalendarRead(_merge([tuple(map(clock.parse, read[0]["range"])) for read in whole
                                if read[0]["range"] and not any(page["omitted"] for page in read)]))


def batches(run: int) -> list[dict]:
    """One batch per store the run read or tried to read."""
    folded = (_fold(run, store, _pages(run, store)) for store in STORES)
    return [found.batch for found in folded if found]


def reader(config: dict) -> Reader:
    """The people map and the owner's accounts (config `self_ids`: addresses and account ids)."""
    try:
        known = people.load(config.get("map_dir")).people
    except (people.MapError, ValueError):
        known = ()
    mine = {p["address"].lower() for p in known if p["role"] == "self" and "address" in p}
    return Reader(clock.now(), {p["address"].lower(): p for p in known if "address" in p},
                  frozenset(mine | {str(i).lower() for i in config.get("self_ids", [])}))


# --------------------------------------------------------------------------
# 3. The connector


def _served() -> list[int]:
    """The run that DESKSTACK_RUN names when it is open, else every open run, newest first."""
    now, named = clock.now(), os.environ.get("DESKSTACK_RUN")
    return [run for run in _runs() if _open(_run_state(run), now) and named in (None, "", str(run))]


def _people_ids(record: dict) -> set[str]:
    group = record["people"]
    persons = [group["from"]] if "from" in group else []
    persons += group.get("to", []) + group.get("cc", []) + [a["person"] for a in group.get("attendees", [])]
    return {p["person_id"] for p in persons if "person_id" in p}


def _matches(record: dict, query: Query) -> bool:
    data = record["data"]
    needle = query.text.casefold() if query.text is not None else ""
    return ((query.since is None or clock.parse(record["updated_at"]) >= query.since)
            and (query.until is None or clock.parse(record["at"]) < query.until)
            and (not query.person_ids or bool(_people_ids(record) & set(query.person_ids)))
            and (query.thread_id is None or data.get("thread_id") == query.thread_id)
            and (query.series_id is None or data.get("series_id") == query.series_id)
            and (needle in record["title"].casefold() or needle in record["body"]["text"].casefold()))


class HarnessConnector(ReadOnlyConnector):
    """What an open run read from one store. The run is DESKSTACK_RUN, else the newest open run with the store.

    `runs` names other runs to serve, also ended ones (`last_read`).
    """

    def __init__(self, store: str, config: dict | None = None, runs: list[int] | None = None):
        self.store = store
        candidates = _served() if runs is None else runs
        found = next((f for f in (_fold(run, store, _pages(run, store)) for run in candidates) if f), None)
        if found is None:
            raise ConnectorUnavailable(store, "no open run has read it")
        if found.batch["status"] == "failed":
            raise ConnectorUnavailable(store, found.batch["reason"])
        self._missing = found.batch.get("reason")
        self._records, self._read, self._periods = found.records, found, found.periods
        if store in MESSAGE_STORES:
            others = (_fold(run, store, _pages(run, store)) for run in _runs() if run != found.batch["run"])
            earlier = [fold for fold in others if fold]
            for fold in earlier:
                for record in fold.records.values():
                    self._records.setdefault(record["id"], record)
            self._periods = _merge([period for fold in [found, *earlier] for period in fold.periods])

    def _covers(self, query: Query) -> bool:
        """Whether the period the query asks about was read in full. A bound it leaves open is that of the read."""
        if not self._read.periods:
            return False
        since, until = self._read.periods[0][0], query.until
        if self.store in MESSAGE_STORES and query.since:
            since = query.since  # for other stores it bounds the last change, not the time of the record
        if self.store == "calendar":
            until = until or self._read.periods[-1][1]
        else:  # nothing lies after the read, so a caller whose clock went on asks no more than that
            until = min(until or self._read.horizon, self._read.horizon)
        return since < until and any(start <= since and until <= end for start, end in self._periods)

    def list(self, query: Query) -> list[dict]:
        rows = [r for r in self._records.values() if _matches(r, query)]
        rows.sort(key=lambda r: (clock.parse(r["at"]), r["id"]))
        reason = self._missing or (None if self._covers(query) else "not_covered")
        if len(rows) > query.limit:
            rows, reason = rows[len(rows) - query.limit:], reason or "limit"
        if reason:
            raise ConnectorIncomplete(self.store, reason, rows)
        return rows

    def get(self, record_id: str) -> dict | None:
        record = self._records.get(record_id)
        if record is None and not self._gone(record_id):
            raise ConnectorIncomplete(self.store, self._missing or "not_covered", [])
        return record

    @cached_property
    def _seen(self) -> dict[str, dict]:
        """The newest form of every record of this store that is still on the stage, by id."""
        seen: dict[str, dict] = {}
        for run in _runs():
            for page in reversed(_pages(run, self.store)):
                for record in page["records"]:
                    seen.setdefault(record["id"], record)
        return seen

    def _gone(self, record_id: str) -> bool:
        """Whether a record this read does not hold was seen before, at a time that this read covers in full."""
        known = self._seen.get(record_id)
        if known is None:
            return False
        if self.store == "linear" and not known["data"]["assignee_is_self"]:
            return False  # the read may have been the owner's list, which never held it
        at = clock.parse(known["at"])
        return any(since <= at < until for since, until in self._periods)


def last_read(store: str) -> tuple[HarnessConnector, dict[str, datetime]] | None:
    """The newest read of a store on the stage that did not fail, and when it read each record. None without one.

    It is not the state of now, and it has no texts once its run ended. A caller says when it was read.
    A run with a page that cannot be used is passed over: an older read is better than none.
    """
    for run in _runs():
        try:
            pages = [page for page in _pages(run, store) if not page["failed"]]
            times = {record["id"]: clock.parse(page["read_at"]) for page in pages for record in page["records"]}
            return HarnessConnector(store, runs=[run]), times
        except (ConnectorUnavailable, ValueError, KeyError, TypeError, AttributeError, OSError):
            continue
    return None
