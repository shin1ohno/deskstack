"""Decision log (principle 13): `DESKSTACK_HOME/decisions.jsonl`, append-only.

Gate GT21: a decision is recorded only with a source where a decision was
actually made: the conversation, the CoS ledger or the decision log itself.
A document that merely lists options is never a source (principle 17).
"""

from __future__ import annotations

from deskstack import clock, store

SOURCE_KINDS = ("conversation", "cos_ledger", "decision_log")


class SourceRefused(ValueError):
    """The decision names a source where nothing was decided (gate GT21)."""

    gate = "GT21"


def record(decision: str, reason: str, decider: str, source: dict, *,
           kind: str = "decision", item_id: str | None = None, review_on: str | None = None,
           category: str | None = None, refers_to: str | None = None,
           result: str | None = None) -> dict:
    """Append one decision, correction or result line and return it."""
    if source.get("kind") not in SOURCE_KINDS:
        raise SourceRefused(
            f"source kind {source.get('kind')!r} is not where a decision is made; "
            f"use one of {', '.join(SOURCE_KINDS)}")
    if kind == "correction" and not category:
        raise ValueError("a correction needs its category")
    if kind == "result" and not refers_to:
        raise ValueError("a result needs refers_to")
    line = {"v": 1, "at": clock.stamp(), "decision": decision, "reason": reason,
            "decider": decider, "source": source, "item_id": item_id, "review_on": review_on,
            "kind": kind, "category": category, "refers_to": refers_to, "result": result}
    return store.append("decisions", {k: v for k, v in line.items() if v is not None})


def entries(kind: str | None = None) -> list[dict]:
    """Every line in order, optionally of one kind (a line without kind is a decision)."""
    return [line for line in store.read_all("decisions")
            if kind is None or line.get("kind", "decision") == kind]


def due_for_review(day: str | None = None) -> list[dict]:
    """Decisions whose review date falls on `day` (YYYY-MM-DD, default today by the clock)."""
    day = day or clock.now().date().isoformat()
    return [line for line in entries("decision")
            if line.get("review_on") and clock.parse(line["review_on"]).date().isoformat() == day]
