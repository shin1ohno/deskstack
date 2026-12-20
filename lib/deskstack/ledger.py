"""Secretary ledger: what the secretary holds for the owner (principle 8).

`DESKSTACK_HOME/ledger.jsonl` is append-only (contracts/schemas/ledger-item.schema.json):
one event per line, `open`, `update` or `close`. The current state of an item
is the fold of its events. An item's lifecycle is

    (absent) --open--> open --update*--> open --close--> closed --mark_seen?--> seen

Only `mark_seen` follows a close; it hides a finished item from the board's
done column and changes nothing else. Gates:

- GT20: a `decision_pending` item needs options that pass `questions.validate`.
- GT26: a decision whose decider is not the owner is never put to the owner;
  it becomes a `reply_needed` item (draft a request to the decider), waiting
  on the decider.
"""

from __future__ import annotations

from deskstack import clock, ids, questions, store

SELF = "p-self"

# State an item starts in when the caller gives none.
DEFAULT_STATE = {
    "commitment": "todo",
    "awaiting_reply": "waiting",
    "decision_pending": "needs-user",
    "tracking": "waiting",
    "light_worker": "doing",
    "draft_pending": "needs-user",
    "reply_needed": "needs-user",
}

DEFAULT_NEXT_ACTION = {
    "decision_pending": "choose",
    "draft_pending": "approve",
    "reply_needed": "reply",
}

# Fields an update may change. `kind` and `item_id` are immutable.
MUTABLE = ("title", "state", "counterpart", "decider", "due", "since", "next_action",
           "options", "source", "links", "seen_at", "checklist")


class LedgerError(ValueError):
    """The event breaks the ledger's rules. `gate` names the gate, when one applies."""

    def __init__(self, message: str, gate: str | None = None):
        super().__init__(message)
        self.gate = gate


class UnknownItem(LedgerError):
    """No open event exists for the item id."""


class ClosedItem(LedgerError):
    """The item was closed; a closed item takes no further event."""


def _clean(fields: dict) -> dict:
    return {k: v for k, v in fields.items() if v is not None}


def _check_decision(fields: dict) -> None:
    """GT20: options of a decision are 2-3 choices, keep, one recommendation, costs."""
    errors = questions.validate(fields.get("options") or [])
    if errors:
        raise LedgerError("decision options rejected: " + "; ".join(errors), gate="GT20")
    if not fields.get("decider"):
        raise LedgerError("a pending decision needs its decider", gate="GT20")


def _fresh_id() -> str:
    """A new item id that no event in the ledger uses yet.

    Ids carry only 16 random bits per day, so a busy day can draw one twice;
    a reused id would merge two items in the fold.
    """
    taken = {event["item_id"] for event in store.read_all("ledger")}
    for _ in range(64):
        candidate = ids.new("it")
        if candidate not in taken:
            return candidate
    raise LedgerError("no free item id for today")


def open_item(kind: str, title: str, **fields) -> str:
    """Append an `open` event and return the new item id.

    A `decision_pending` item whose decider is someone else is recorded as a
    `reply_needed` item waiting on that person (GT26): the owner is asked to
    send a request, never to decide.
    """
    fields = _clean(fields)
    now = clock.stamp()
    if kind == "decision_pending":
        _check_decision(fields)
        if fields["decider"] != SELF:
            decider = fields.pop("decider")
            fields.pop("options")
            kind = "reply_needed"
            title = f"依頼文の下書き（決定者 {decider}）: {title}"[:120]
            fields["counterpart"] = decider
            fields["state"] = "waiting"
            fields["next_action"] = "reply"
    fields.setdefault("state", DEFAULT_STATE[kind])
    if kind in DEFAULT_NEXT_ACTION:
        fields.setdefault("next_action", DEFAULT_NEXT_ACTION[kind])
    fields.setdefault("since", now)
    item_id = _fresh_id()
    event ={"v": 1, "at": now, "op": "open", "item_id": item_id, "kind": kind, "title": title}
    event.update(fields)
    store.append("ledger", event)
    return item_id


def _current(item_id: str) -> dict:
    item = fold().get(item_id)
    if item is None:
        raise UnknownItem(f"no ledger item {item_id}")
    if item["closed"]:
        raise ClosedItem(f"ledger item {item_id} is closed")
    return item


def update(item_id: str, **fields) -> dict:
    """Append an `update` event to an open item and return its folded state."""
    fields = _clean(fields)
    unknown = sorted(set(fields) - set(MUTABLE))
    if unknown:
        raise LedgerError(f"fields cannot be updated: {unknown}")
    item = _current(item_id)
    if "options" in fields or (item["kind"] == "decision_pending" and "decider" in fields):
        merged = {"options": item.get("options"), "decider": item.get("decider"), **fields}
        _check_decision(merged)
        if merged["decider"] != SELF:
            raise LedgerError("the decider of a pending decision cannot become someone else; "
                              "close it and open a new one", gate="GT26")
    event = {"v": 1, "at": clock.stamp(), "op": "update", "item_id": item_id}
    event.update(fields)
    store.append("ledger", event)
    return fold()[item_id]


def close(item_id: str, reason: str, result_link: str | None = None, state: str = "done") -> dict:
    """Append a `close` event (state done, or failed) and return the folded item."""
    if state not in ("done", "failed"):
        raise LedgerError(f"a closed item is done or failed, not {state!r}")
    _current(item_id)
    event = {"v": 1, "at": clock.stamp(), "op": "close", "item_id": item_id,
             "state": state, "close_reason": reason}
    if result_link:
        event["result_link"] = result_link
    store.append("ledger", event)
    return fold()[item_id]


def _is_seen_mark(event: dict) -> bool:
    extra = {k for k in event if k not in ("v", "at", "op", "item_id")}
    return event["op"] == "update" and extra == {"next_action"} and event["next_action"] == "none"


def mark_seen(item_id: str) -> dict:
    """The owner saw a finished item: it leaves the board's done column (board.md).

    The one event allowed after a close is this update with only
    `next_action: none`; it changes no state.
    """
    item = fold().get(item_id)
    if item is None:
        raise UnknownItem(f"no ledger item {item_id}")
    if not item["closed"]:
        raise LedgerError(f"ledger item {item_id} is not finished yet")
    store.append("ledger", {"v": 1, "at": clock.stamp(), "op": "update", "item_id": item_id,
                            "next_action": "none"})
    return fold()[item_id]


def fold(events: list[dict] | None = None) -> dict[str, dict]:
    """Current state of every item: item_id -> fields plus opened_at, updated_at, closed.

    Events after a close, and updates for unknown items, are ignored here (they
    cannot be written through this module; a hand-edited file is read safely).
    """
    items: dict[str, dict] = {}
    for event in store.read_all("ledger") if events is None else events:
        item_id = event["item_id"]
        if event["op"] == "open":
            if item_id in items:
                continue
            item = {k: v for k, v in event.items() if k not in ("v", "op", "at")}
            item.update(opened_at=event["at"], updated_at=event["at"], closed=False)
            items[item_id] = item
            continue
        item = items.get(item_id)
        if item is not None and item["closed"] and _is_seen_mark(event):
            item["seen_folded"] = True
            continue
        if item is None or item["closed"]:
            continue
        for key, value in event.items():
            if key not in ("v", "op", "at", "item_id", "kind"):
                item[key] = value
        item["updated_at"] = event["at"]
        if event["op"] == "close":
            item["closed"] = True
            item["closed_at"] = event["at"]
    return items


def list_items(state: str | None = None, kind: str | None = None,
               include_closed: bool = False) -> list[dict]:
    """Folded items, filtered; ordered by due ascending (no due last), then updated descending."""
    chosen = [item for item in fold().values()
              if (include_closed or not item["closed"])
              and (state is None or item.get("state") == state)
              and (kind is None or item.get("kind") == kind)]
    with_due = sorted((i for i in chosen if i.get("due")),
                      key=lambda i: (clock.parse(i["due"]), -clock.parse(i["updated_at"]).timestamp()))
    without = sorted((i for i in chosen if not i.get("due")),
                     key=lambda i: -clock.parse(i["updated_at"]).timestamp())
    return with_due + without
