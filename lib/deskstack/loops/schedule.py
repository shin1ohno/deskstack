"""When a loop is due (contracts/schemas/internal.schema.json, $defs/schedule). Pure functions.

A loop is due when one of its times has passed and no run that started at or after that time
succeeded. Only the latest passed time counts, so any number of missed times make one run.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WORKING_DAYS = WEEKDAYS[:5]
WORKING_HOURS = (time(9), time(19))  # contracts/conventions.md, "Time"
RETRY_AFTER = timedelta(minutes=30)  # a loop that keeps failing must not start a model at every check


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


def next_working_day(day: date) -> date:
    day += timedelta(days=1)
    while WEEKDAYS[day.weekday()] not in WORKING_DAYS:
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
        failed: datetime | None = None) -> datetime | None:
    """The passed time that still needs a run, or None.

    `added` is when the loop joined the timetable. Earlier times are not its own. `succeeded` and
    `failed` are the starts of the last run that succeeded and of the last one that failed.
    """
    slot = latest(table, now)
    if slot is None or added is None or slot < added or (succeeded and succeeded >= slot):
        return None
    if failed and failed >= slot and now < failed + RETRY_AFTER:
        return None
    return slot
