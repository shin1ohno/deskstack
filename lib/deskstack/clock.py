"""The only clock product code may read (contracts/conventions.md, "Time")."""

from __future__ import annotations

import os
from datetime import datetime

FIXTURE_NOW = "2027-01-12T10:00:00+09:00"


def parse(value: str) -> datetime:
    """Parse an RFC 3339 timestamp; reject one without an explicit offset."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without offset: {value!r}")
    return parsed


def now() -> datetime:
    """`DESKSTACK_NOW` when set, else the system clock, always offset-aware."""
    fixed = os.environ.get("DESKSTACK_NOW")
    if fixed:
        return parse(fixed)
    return datetime.now().astimezone()


def stamp(moment: datetime | None = None) -> str:
    """RFC 3339 text for `moment` (default: now()), second precision."""
    return (moment or now()).isoformat(timespec="seconds")
