"""Notice log and pending-digest queue (principle 25, contracts/schemas/notice.schema.json).

Gate GT03: a notice whose subject key and state hash equal the last notice
recorded for that key is not sent again. `claim` keeps this true when several
processes hold the same notice.
"""

from __future__ import annotations

import hashlib
import json

from deskstack import clock, store


def state_hash(facts) -> str:
    """First 16 hex of sha256 over the canonical JSON of the facts a notice states."""
    canonical = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _last_hash(subject_key: str) -> str | None:
    last = None
    for line in store.read_all("notices"):
        if line["subject_key"] == subject_key:
            last = line["state_hash"]
    return last


def should_notify(subject_key: str, state_hash_value: str) -> bool:
    """False when the last notice for this key stated the same facts."""
    return _last_hash(subject_key) != state_hash_value


def record(loop: str, subject_key: str, state_hash_value: str, channel: str, line: str) -> dict:
    """Append a sent notice to notices.jsonl."""
    return store.append("notices", {
        "v": 1, "at": clock.stamp(), "file": "notices", "loop": loop,
        "subject_key": subject_key, "state_hash": state_hash_value,
        "channel": channel, "line": line,
    })


def claim(loop: str, subject_key: str, state_hash_value: str, channel: str, line: str) -> dict | None:
    """Record the notice and return it, or return None when it was already told.

    The check and the record happen under one lock, so of several processes
    claiming the same notice exactly one gets it. Show the line only after a
    claim returned it. A process that dies between the two loses the line.
    """
    with store.lock("notices"):
        if not should_notify(subject_key, state_hash_value):
            return None
        return record(loop, subject_key, state_hash_value, channel, line)


def enqueue(loop: str, subject_key: str, state_hash_value: str, channel: str, line: str,
            recheck: dict) -> dict:
    """Hold a notice for the next session (delivery 2A); `recheck` says how to confirm it at flush time."""
    return store.append("queue", {
        "v": 1, "at": clock.stamp(), "file": "queue", "loop": loop,
        "subject_key": subject_key, "state_hash": state_hash_value,
        "channel": channel, "line": line, "recheck": recheck,
    })


def pending() -> list[dict]:
    """Queued notices that no later queue line has flushed or dropped, each state at its last place.

    A closing line closes only what was queued before it. A subject that returns to an earlier state is
    therefore pending again, after the states that it had in between.
    """
    held: dict[tuple[str, str], dict] = {}
    for line in store.read_all("queue"):
        state = (line["subject_key"], line["state_hash"])
        held.pop(state, None)
        if "flushed_at" not in line:
            held[state] = line
    return list(held.values())


def mark_flushed(entry: dict, dropped_reason: str | None = None) -> dict:
    """Append a queue line that closes `entry`, optionally saying why it was dropped."""
    closing = {
        "v": 1, "at": clock.stamp(), "file": "queue", "loop": entry["loop"],
        "subject_key": entry["subject_key"], "state_hash": entry["state_hash"],
        "flushed_at": clock.stamp(),
    }
    if dropped_reason is not None:
        closing["dropped_reason"] = dropped_reason
    return store.append("queue", closing)
