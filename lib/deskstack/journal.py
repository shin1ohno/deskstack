"""Journal: one line per request or loop run (measurement items of the design).

`begin` returns an open entry without writing anything; `end` completes it and
appends exactly one line to `DESKSTACK_HOME/journal.jsonl`. The entry holds
subjects and classes only, never content (G3): `subject` is capped at 120
characters by the schema and callers pass a subject line, not a body.
"""

from __future__ import annotations

from deskstack import clock, store

ORIGINS = ("user", "loop")


def begin(origin: str, *, subject: str | None = None, loop: str | None = None,
          received_at: str | None = None) -> dict:
    """An open entry for a request received now (or at `received_at`)."""
    if origin not in ORIGINS:
        raise ValueError(f"origin must be one of {ORIGINS}")
    if origin == "loop" and not loop:
        raise ValueError("a loop entry names its loop")
    entry = {"v": 1, "origin": origin, "received_at": received_at or clock.stamp()}
    if loop:
        entry["loop"] = loop
    if subject:
        entry["subject"] = subject[:120]
    return entry


def acknowledge(entry: dict, at: str | None = None) -> dict:
    """Record the time the receipt went back to the owner (principle 6)."""
    return {**entry, "acknowledged_at": at or clock.stamp()}


def end(entry: dict, *, lane: str, **fields) -> dict:
    """Complete `entry` with the lane and any journal fields, append it, return it."""
    line = {**entry, **{k: v for k, v in fields.items() if v is not None}, "lane": lane}
    line.setdefault("returned_at", clock.stamp())
    line["at"] = line["returned_at"]
    return store.append("journal", line)


def entries() -> list[dict]:
    return store.read_all("journal")
