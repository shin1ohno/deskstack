"""When a loop is due (contracts/schemas/internal.schema.json, $defs/schedule). Pure functions.

A loop is due when one of its times has passed and no run that started at or after that time
succeeded. Only the latest passed time counts, so any number of missed times make one run.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterable

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WORKING_DAYS = WEEKDAYS[:5]
WORKING_HOURS = (time(9), time(19))  # contracts/conventions.md, "Time"
RETRY_AFTER = timedelta(minutes=30)  # doubled by each further failure: a night or a weekend must not cost many runs
MANY = 3  # a loop that failed this often in the working hours of one day is broken
BROKEN_PAUSE = timedelta(hours=2)  # between the tries of a broken loop: it works again soon after a long outage


class Unsupported(Exception):
    """The schedule holds a rule that this version cannot follow."""


def timetable(entry: dict) -> dict:
    """The schedule of one config/loops.json entry. Without `schedule`, its interval and batch time."""
    table = entry.get("schedule")
    if table is None:
        table = {"every_minutes": entry["interval_minutes"]}
        if "batch_at" in entry:
            table["at"] = [entry["batch_at"]]
    if "after_event" in table:
        raise Unsupported("after_event")
    return table


def is_working_day(day: date) -> bool:
    return WEEKDAYS[day.weekday()] in WORKING_DAYS


def next_working_day(day: date) -> date:
    day += timedelta(days=1)
    while not is_working_day(day):
        day += timedelta(days=1)
    return day


def _times(table: dict, day: date, now: datetime) -> list[datetime]:
    """The times of one day, in now's offset."""
    if WEEKDAYS[day.weekday()] not in table.get("weekdays", WORKING_DAYS):
        return []
    times = [datetime.combine(day, time.fromisoformat(t), now.tzinfo) for t in table.get("at", [])]
    if "every_minutes" in table:
        slot, end = (datetime.combine(day, hour, now.tzinfo) for hour in WORKING_HOURS)
        while slot < end:
            times.append(slot)
            slot += timedelta(minutes=table["every_minutes"])
    return times


def latest(table: dict, now: datetime) -> datetime | None:
    """The newest time that has passed. Every weekday comes round within a week."""
    return max((t for back in range(8) for t in _times(table, now.date() - timedelta(days=back), now) if t <= now),
               default=None)


def following(table: dict, now: datetime) -> datetime | None:
    """The first time after now."""
    return min((t for ahead in range(8) for t in _times(table, now.date() + timedelta(days=ahead), now) if t > now),
               default=None)


def _sure_time(table: dict, now: datetime) -> datetime | None:
    """The newest passed time that a pause may not skip: the first time of today, or a fixed time."""
    fixed = {name: rule for name, rule in table.items() if name != "every_minutes"}
    return max((t for t in (latest(fixed, now), min(_times(table, now.date(), now), default=None)) if t and t <= now),
               default=None)


def _in_working_hours(start: datetime) -> bool:
    return is_working_day(start.date()) and WORKING_HOURS[0] <= start.time() < WORKING_HOURS[1]


def _pause_end(table: dict, now: datetime, slot: datetime, failed: list[datetime],
               by_hand: Iterable[datetime]) -> datetime | None:
    """When the pause after the failures ends. None without one.

    Each failure since `slot` doubles the pause, and the next time starts that count again, because one failure
    must not delay it. A loop with a time every 30 minutes would so start 24 runs a day while it is broken.
    From MANY failures in the working hours of today on, BROKEN_PAUSE therefore lies between two tries,
    whatever times pass. Runs by hand do not count for that, and each `_sure_time` still gets one try.
    """
    ends = []
    tries = [start for start in failed if start >= slot]
    if tries:
        ends.append(max(tries) + RETRY_AFTER * 2 ** (len(tries) - 1))
    own = [start.astimezone(now.tzinfo) for start in failed if start not in by_hand]
    today = [start for start in own if start.date() == now.date() and _in_working_hours(start)]
    sure = _sure_time(table, now)
    if len(today) >= MANY and (sure is None or max(own) >= sure):
        ends.append(max(today) + BROKEN_PAUSE)
    return max(ends, default=None)


def _open(table: dict, now: datetime, added: datetime | None, succeeded: datetime | None,
          failed: Iterable[datetime], by_hand: Iterable[datetime]) -> tuple[datetime, datetime | None] | None:
    """(the passed time that still needs a run, the end of the pause before its next try), or None."""
    slot = latest(table, now)
    if slot is None or added is None or slot < added or (succeeded and succeeded >= slot):
        return None
    since = [start for start in failed if start >= added and (succeeded is None or start > succeeded)]
    return slot, _pause_end(table, now, slot, since, by_hand)


def due(table: dict, now: datetime, added: datetime | None, succeeded: datetime | None = None,
        failed: Iterable[datetime] = (), by_hand: Iterable[datetime] = ()) -> datetime | None:
    """The passed time that still needs a run, or None.

    `added` is when the loop joined the timetable. Earlier times are not its own. `succeeded` is the
    start of the last run that succeeded, `failed` the starts of the runs that did not. `by_hand` are those
    of them that the owner started.
    """
    slot, pause_end = _open(table, now, added, succeeded, failed, by_hand) or (None, None)
    return None if pause_end and now < pause_end else slot


def paused_until(table: dict, now: datetime, added: datetime | None, succeeded: datetime | None = None,
                 failed: Iterable[datetime] = (), by_hand: Iterable[datetime] = ()) -> datetime | None:
    """The next try of a loop that needs a run now and pauses after its failures. None when it does not pause."""
    history = (added, succeeded, failed, by_hand)
    moment, found = now, _open(table, now, *history)
    while found and found[1] and moment < found[1]:
        moment = min(found[1], following(table, moment) or found[1])  # a new time can end the pause
        found = _open(table, moment, *history)
    return moment if moment > now else None
