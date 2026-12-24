"""The only clock product code may read (contracts/conventions.md, "Time")."""

from __future__ import annotations

import os
import re
from datetime import datetime

FIXTURE_NOW = "2027-01-12T10:00:00+09:00"


def read_iso(value: str) -> datetime:
    """`datetime.fromisoformat` for RFC 3339 text on every supported Python; the offset may be missing.

    Before Python 3.11 it reads no "Z" and only 3 or 6 fraction digits. Later versions pad the fraction or cut it
    to 6 digits, which is what this does for every version.
    """
    text = value.replace("Z", "+00:00")
    return datetime.fromisoformat(re.sub(r"\.(\d+)", lambda match: "." + match.group(1)[:6].ljust(6, "0"), text))


def parse(value: str) -> datetime:
    """Parse an RFC 3339 timestamp; reject one without an explicit offset."""
    parsed = read_iso(value)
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
