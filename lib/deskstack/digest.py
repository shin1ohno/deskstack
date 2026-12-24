"""Notices held while no session was open, shown when the owner returns (LC-1).

Gate GT25: every queued notice is checked against the current state of what
it is about before it is shown (principle 22). A notice whose subject has
since been resolved is dropped with `dropped_reason: resolved`; an older
notice about a subject that has a newer one is dropped as `superseded`; one
the owner was already told in an open session is dropped as
`already_notified`. Everything else is shown once, in the first output of
the session, and recorded in notices.jsonl so it is not told again.
"""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Callable

from deskstack import clock, notices
from deskstack.connectors.base import ConnectorUnavailable

OPEN_STATES = ("todo", "doing", "waiting", "needs-user")
SOURCE_KINDS = ("event_upcoming", "record_unchanged")  # checked against a source, not against the ledger


def _store_of(record_id: str) -> str:
    return record_id.split(":", 1)[0]


def _get(connectors: dict, record_id: str) -> tuple[bool, dict | None]:
    """(available, record). Unavailable means the state cannot be checked now."""
    connector = connectors.get(_store_of(record_id))
    if connector is None:
        return False, None
    try:
        return True, connector.get(record_id)
    except ConnectorUnavailable:
        return False, None


def _closed(record: dict) -> bool:
    data = record.get("data", {})
    return data.get("state") in ("done", "cancelled") or data.get("status") == "cancelled"


def recheck(entry: dict, now: datetime, connectors: dict, ledger_items: dict[str, dict]) -> str:
    """'show', 'resolved', 'superseded' or 'unknown' for one queued notice.

    `ledger_items` maps item_id to the folded current state of that item.
    """
    rule = entry.get("recheck") or {"kind": "always"}
    kind, ref = rule.get("kind", "always"), rule.get("ref", "")
    if kind == "always":
        return "show"
    if kind == "ledger_item_open":
        item = ledger_items.get(ref)
        if item is None:
            return "unknown"  # not in this ledger: cannot tell, so never dropped silently
        return "show" if item.get("state") in OPEN_STATES and not item.get("closed") else "resolved"
    available, record = _get(connectors, ref)
    if not available:
        return "unknown"
    if record is None:
        return "resolved"
    if kind == "event_upcoming":
        data = record.get("data", {})
        if data.get("status") == "cancelled" or data.get("self_response") == "declined":
            return "resolved"
        return "show" if clock.parse(data["start"]) > now else "resolved"
    if kind == "record_unchanged":
        if clock.parse(record["updated_at"]) <= clock.parse(entry["at"]):
            return "show"
        return "resolved" if _closed(record) else "superseded"
    return "show"


def _width(line: str) -> int:
    """The characters of a line and its line end as Claude Code counts them, in UTF-16 units."""
    return len(line.encode("utf-16-le")) // 2 + 1


def _read_note(entry: dict, now: datetime, read_at: dict[str, datetime]) -> str:
    """When the source of a notice was read, for one that was checked against an earlier read."""
    rule = entry.get("recheck", {})
    at = read_at.get(_store_of(rule.get("ref", ""))) if rule.get("kind") in SOURCE_KINDS else None
    if at is None:
        return ""
    at = at.astimezone(now.tzinfo)
    return f"（{at:%H:%M} に読んだ予定）" if at.date() == now.date() else f"（{at:%m/%d %H:%M} に読んだ予定）"


def flush(now: datetime, connectors: dict, ledger_items: dict[str, dict],
          moved: Callable[[dict], dict | None] = lambda entry: None, room: int | None = None,
          read_at: dict[str, datetime] | None = None) -> dict:
    """Check every pending queued notice, close it in the queue, and return what to show.

    Returns {"lines": [...], "shown": [...], "dropped": [{entry, reason}], "unchecked": [...], "moved": [...],
    "left": how many notices stay queued}. They stay when their lines would not fit in `room` characters
    (the first line of the result, the heading, is not counted). At least one notice is told.
    `moved` says what to tell instead of an entry whose meeting has moved (`loops.l1.moved_notice`). The
    meeting is then told at its time of now, unless the owner was last told that state. `moved` in the result
    holds the notices that were told this way. A notice whose store cannot be read now, or whose check fails, is
    shown with a note that it was not checked, never silently dropped. The type of the error goes to stderr. Each
    notice is claimed before it is shown, so sessions that open together show it once (GT03). `read_at` names
    the stores whose connector serves an earlier read, with its time. A line checked against one says that time.
    """
    pending = sorted(notices.pending(), key=lambda q: clock.parse(q["at"]))  # stable: queue order
    latest = {}
    for entry in pending:
        latest[entry["subject_key"]] = entry
    shown, dropped, unchecked, replaced, lines = [], [], [], [], []
    left, used = 0, 0
    for at, entry in enumerate(pending):
        verdict, current = "superseded", None
        if latest[entry["subject_key"]] is entry:
            try:
                verdict = recheck(entry, now, connectors, ledger_items)
                current = moved(entry) if verdict == "show" else None
            except ConnectorUnavailable:
                verdict = "unknown"
            except Exception as exc:  # noqa: BLE001  the notices claimed before this one would be lost
                print(f"deskstack digest: {type(exc).__name__} in the check of a notice", file=sys.stderr)
                verdict = "unknown"
        if current and current["line"] is None:
            verdict = "superseded"
        line = current["line"] if current else entry["line"]
        if verdict == "unknown":
            line = f"{line}（今の状態は未確認）"
        elif verdict == "show":
            line += _read_note(entry, now, read_at or {})
        reason = verdict if verdict in ("resolved", "superseded") else None
        if reason is None and room is not None and lines and used + _width(line) > room:
            left = len(pending) - at
            break
        if reason is None and notices.claim(entry["loop"], entry["subject_key"], (current or entry)["state_hash"],
                                            "on_open", line[:300]) is None:
            reason = "already_notified"
        notices.mark_flushed(entry, dropped_reason=reason)
        if reason:
            dropped.append({"entry": entry, "reason": reason})
            continue
        if verdict == "unknown":
            unchecked.append(entry)
        if current:
            replaced.append(current)
        shown.append(entry)
        lines.append(line)
        used += _width(line)
    if lines:
        lines.insert(0, f"閉じていた間の動き {len(lines)} 件（{clock.stamp(now)} に確認）")
    return {"lines": lines, "shown": shown, "dropped": dropped, "unchecked": unchecked, "moved": replaced,
            "left": left}
