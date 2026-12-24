"""Journal: one line per request or loop run (measurement items of the design).

`begin` returns an open entry without writing anything; `end` completes it and
appends exactly one line to `DESKSTACK_HOME/journal.jsonl`. The entry holds
subjects and classes only, never content (G3): `subject` is capped at 120
characters by the schema and callers pass a subject line, not a body.
"""

from __future__ import annotations

from deskstack import clock, contracts, skills_index, store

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


def with_route(route: dict, lane: str, fields: dict) -> dict:
    """`fields` completed with what the routing decision `route` already says.

    The weekly metrics read these fields, so they come from the decision and not from the memory of a model.
    A value in `fields` wins. When it names another model than the route did, the reason that the route gives
    for its own choice does not explain that model and is left out.
    """
    errors = contracts.validate(route, contracts.load_schema("route"))
    if errors:
        raise contracts.SchemaError(errors)
    if route["lane"] != lane:
        raise ValueError(f"the route says lane {route['lane']!r}, not {lane!r}")
    model = route["model"]
    copied = {"work_type": route["work_type"], "model": model["chosen"], "model_first_choice": model["first_choice"]}
    if fields.get("model", model["chosen"]) == model["chosen"]:
        copied["fallback_reason"] = model.get("fallback_reason")
    if "retry_exhausted" in route["reasons"]:
        copied["escalated"] = True
    if lane == "light":  # the only lane where this session gives skills to a worker
        copied["skills_given"] = route["skills"]
    line = {**copied, **fields}
    if "skills_given" in line:
        line.setdefault("tokens_loaded", skills_index.tokens(line["skills_given"]))
    return line


def entries() -> list[dict]:
    return store.read_all("journal")


def fork_mark(cos_task_id: str, tab: str, next_return: str) -> dict:
    """The mark left in the conversation when work forks to a controller (D-1).

    What went where and what comes back: the CoS task id (its board row comes
    from the CoS ledger, not from a secretary item), the tab, and the next return.
    """
    if not (cos_task_id and tab and next_return):
        raise ValueError("a fork mark needs the CoS task id, the tab and the next return")
    return {"cos_task_id": cos_task_id, "tab": tab[:80], "next_return": next_return[:200]}
