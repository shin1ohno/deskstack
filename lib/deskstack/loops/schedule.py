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
MANY = 3  # from this many failures in one day on, the next time does not start the count again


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


def due(table: dict, now: datetime, added: datetime | None, succeeded: datetime | None = None,
        failed: Iterable[datetime] = ()) -> datetime | None:
    """The passed time that still needs a run, or None.

    `added` is when the loop joined the timetable. Earlier times are not its own. `succeeded` is the
    start of the last run that succeeded, `failed` the starts of the runs that did not.

    Each failure doubles the pause before the next try. The next time starts the count again, because one
    failure must not delay it. A loop that failed MANY times today since its last success is broken, and its
    failures of the whole day count then: otherwise a loop with a time every 30 minutes starts 24 runs a day.
    """
    slot = latest(table, now)
    if slot is None or added is None or slot < added or (succeeded and succeeded >= slot):
        return None
    failed = [start for start in failed if start >= added and (succeeded is None or start > succeeded)]
    today = {start for start in failed if start.astimezone(now.tzinfo).date() == now.date()}
    tries = {start for start in failed if start >= slot} | (today if len(today) >= MANY else set())
    if tries and now < max(tries) + RETRY_AFTER * 2 ** (len(tries) - 1):
        return None
    return slot
