"""Identifiers of the form <prefix>-<YYYYMMDD>-<4 hex> (contracts/conventions.md)."""

from __future__ import annotations

import os
import random
from datetime import datetime

from deskstack import clock

_rng: random.Random | None = None


def _generator() -> random.Random:
    global _rng
    if _rng is None:
        seed = os.environ.get("DESKSTACK_SEED")
        _rng = random.Random(seed) if seed is not None else random.SystemRandom()
    return _rng


def reset() -> None:
    """Forget the generator so the next call re-reads DESKSTACK_SEED."""
    global _rng
    _rng = None


def task_id() -> str:
    """A Chief of Staff task id: 16 lowercase hex digits (journal `fork.cos_task_id`)."""
    return f"{_generator().getrandbits(64):016x}"


def new(prefix: str, moment: datetime | None = None) -> str:
    day = (moment or clock.now()).strftime("%Y%m%d")
    return f"{prefix}-{day}-{_generator().getrandbits(16):04x}"
