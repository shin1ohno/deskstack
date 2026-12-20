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


def decide(item_id: str, key: str, source_ref: str, reason: str | None = None) -> dict:
    """The owner chose option `key` of a pending decision in this conversation.

    Records one decision line (source = the conversation), closes the ledger
    item as decided and writes a draft announcement; nothing is sent. Returns
    {"decision": line, "draft": draft}.
    """
    from deskstack import ledger, outbound

    item = ledger.fold().get(item_id)
    if item is None or item.get("kind") != "decision_pending" or item["closed"]:
        raise ValueError(f"{item_id} is not an open pending decision")
    if item.get("decider") != ledger.SELF:
        raise ValueError(f"{item_id} is decided by {item.get('decider')}, not the owner")
    option = next((o for o in item["options"] if o["key"] == key), None)
    if option is None:
        raise ValueError(f"{item_id} has no option {key!r}")
    source = {"kind": "conversation", "ref": source_ref}
    line = record(f"{item['title']}: {option['label']}"[:200],
                  (reason or option.get("why") or f"選択肢 {key} を選んだ。代償: {option['cost']}")[:300],
                  ledger.SELF, source, item_id=item_id)
    ledger.close(item_id, "decided")
    draft = outbound.propose(
        "chat_post", {"description": f"決定の告知: {item['title']}"[:200]},
        {"subject": f"決定: {item['title']}"[:200],
         "text": f"{item['title']}は「{option['label']}」に決めました。"},
        "決定を関係者に知らせる。送るのは利用者", source)
    return {"decision": line, "draft": draft}


COS_DECISION_PREFIX = "owner decision:"


def import_cos_decisions(dump: dict) -> list[dict]:
    """Copy owner decisions from a CoS board dump into the log (read only on the CoS side).

    A timeline entry whose text starts with "owner decision:" is a decision the
    owner made in the controller's tab; its source is the CoS ledger, ref
    "<task id>@<time>". Notes and other entries are not decisions. Lines already
    in the log (same ref) are skipped, so a loop may call this every tick.
    """
    known = {line["source"]["ref"] for line in entries() if line["source"]["kind"] == "cos_ledger"}
    rows = list(dump.get("needs_you") or [])
    for group in dump.get("groups") or []:
        rows.extend(group.get("rows") or [])
    added, seen = [], set()
    for row in rows:
        for event in row.get("timeline") or []:
            text = str(event.get("text", ""))
            if not text.startswith(COS_DECISION_PREFIX) or not row.get("id") or not event.get("at"):
                continue
            ref = f"{row['id']}@{event['at']}"
            if ref in known or ref in seen:
                continue
            seen.add(ref)
            topic = str(row.get("topic", ""))
            decision = text[len(COS_DECISION_PREFIX):].strip()
            added.append(record(f"{topic}: {decision}"[:200], "controller のタブで利用者が決めた",
                                "p-self", {"kind": "cos_ledger", "ref": ref}))
    return added
