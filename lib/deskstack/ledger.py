"""Secretary ledger: what the secretary holds for the owner (principle 8).

The rules of an item live in the unified ledger's kernel (skills/chief-of-staff/scripts, plan
section 4.2): `ledger_model` defines an item's events, field shapes and lifecycle and the gates
GT20 and GT26, and `ledger_core.ItemLedger` writes one event at a time under a lock. This module
keeps the secretary's functions and their results and adds the secretary's own rules: the
defaults of a new item, the GT26 redirect and the checks that name the field at fault.

An item's lifecycle is

    (absent) --open--> open --update*--> open --close--> closed --mark_seen?--> seen

Only `mark_seen` follows a close; it hides a finished item from the board's done column and
changes nothing else. Gates:

- GT20: a `decision_pending` item needs options that pass `questions.validate`.
- GT26: a decision whose decider is not the owner is never put to the owner;
  it becomes a `reply_needed` item (draft a request to the decider), waiting
  on the decider.

Where the items live (contracts/board.md, "Item records"):

- By default `DESKSTACK_HOME/ledger.jsonl` (contracts/schemas/ledger-item.schema.json),
  append-only. Rows of version 1 (`op` open, update or close; the seen mark is an update with
  only `next_action: none` after a close) are read as before. Every row this module writes is
  version 2, one kernel item event written flat:
  `{"v": 2, "record": "item", "at", "op", "item_id", "seq", <fields>}` with `op` open, update,
  close or seen.
- With `config.json` `{"ledger": {"root": "<absolute path>"}}`, the unified ledger at that root
  (ledger_store.open_items: `<root>/items/events.jsonl` or the root's SQLite store, plus the item
  mirror when the Chief of Staff client config enables one for that root). New items open there.
  `ledger.jsonl` is still read, and an item that only `ledger.jsonl` holds keeps its events there.
  When both hold an item the unified record wins, and a change that only `ledger.jsonl` holds, or
  another item there under the same id, is an error, never hidden. The root must exist; it is
  never created here.

`migrate` moves the items from the first place to the second. `DESKSTACK_HOME/ledger-root.json` names
one item that the unified ledger holds, so that a config.json without the root, or with another
directory as root, is an error too. `migrate` writes that file, and so does the first command that finds
an item of ledger.jsonl in the unified ledger.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from deskstack import clock, contracts, ids, questions, store

KERNEL = Path(__file__).resolve().parents[2] / "skills" / "chief-of-staff" / "scripts"
if str(KERNEL) not in sys.path:
    sys.path.append(str(KERNEL))  # after deskstack's own paths: the kernel's flat module names
import ledger_model as model  # noqa: E402  (the kernel; ledger_core is imported only to write)

SELF = model.SELF_PERSON

# State an item starts in when the caller gives none.
DEFAULT_STATE = dict(model.ITEM_DEFAULT_STATE)

DEFAULT_NEXT_ACTION = dict(model.ITEM_DEFAULT_NEXT_ACTION)

# Fields an update may change. `kind` and `item_id` are immutable.
MUTABLE = model.ITEM_MUTABLE

ROW_VERSION = 2
ROW_KEYS = ("v", "record", "at", "op", "item_id", "seq")

BINDING = "ledger-root.json"         # {"v": 1, "root": <path>, "item_id": <an item the unified ledger holds>}
ARCHIVE = "ledger.jsonl.migrated"    # ledger.jsonl after `migrate`, byte for byte


class LedgerError(ValueError):
    """The event breaks the ledger's rules. `gate` names the gate, when one applies."""

    def __init__(self, message: str, gate: str | None = None):
        super().__init__(message)
        self.gate = gate


class UnknownItem(LedgerError):
    """No open event exists for the item id."""


class ClosedItem(LedgerError):
    """The item was closed; a closed item takes no further event."""


class _Moved(Exception):
    """The unified ledger took the item over while this write waited for the lock of ledger.jsonl."""


def _clean(fields: dict) -> dict:
    return {k: v for k, v in fields.items() if v is not None}


# ------------------------------------------------------------------ rows of ledger.jsonl

def _is_seen_mark(row: dict) -> bool:
    """A version 1 seen mark: an update with only `next_action: none`."""
    extra = {k for k in row if k not in ROW_KEYS}
    return row["op"] == "update" and extra == {"next_action"} and row["next_action"] == "none"


def row_events(rows: list[dict]) -> list[dict]:
    """Kernel item events for rows of ledger.jsonl, in file order.

    A row the version 1 fold ignores (a second open of an item, an event for an unknown item,
    anything but a seen mark after a close) is skipped, so a hand-edited file reads safely. Each
    event's seq is its place among its item's events in the file.
    """
    events: list[dict] = []
    state: dict[str, str] = {}
    seqs: dict[str, int] = {}
    for row in rows:
        item_id, op, held = row["item_id"], row["op"], state.get(row["item_id"])
        fields = {k: v for k, v in row.items() if k not in ROW_KEYS}
        if op == "open":
            if held is not None:
                continue
            event_type = "item-open"
        elif held == "closed" and (op == "seen" or _is_seen_mark(row)):
            event_type, fields = "item-seen", {}
        elif held != "open" or op == "seen":
            continue
        else:
            fields.pop("kind", None)
            event_type = "item-close" if op == "close" else "item-update"
        seq = seqs.get(item_id, 0) + 1
        events.append(model.make_item_event(event_type, item_id, seq, at=row["at"], fields=fields))
        seqs[item_id] = seq
        state[item_id] = "closed" if event_type in ("item-close", "item-seen") else "open"
    return events


def _row(op: str, item_id: str, seq: int, at: str, fields: dict) -> dict:
    row = {"v": ROW_VERSION, "record": model.ITEM_RECORD, "at": at, "op": op, "item_id": item_id,
           "seq": seq}
    row.update(fields)
    return row


def _check_row(row: dict) -> None:
    """GT01 before the kernel sees the event, so a refusal names the field as the schema does."""
    errors = contracts.validate(row, contracts.load_schema(store.FILES["ledger"]))
    if errors:
        raise contracts.SchemaError(errors)


class _Rows:
    """DESKSTACK_HOME/ledger.jsonl as the item store of an ItemLedger: lock, item_events, append.

    The store was chosen for `item_id` (None: a new item) before the lock was held, and `migrate` may have
    held it since. So the choice is made again under the lock, and _Moved says that it changed.
    """

    def __init__(self, item_id: str | None):
        self.item_id = item_id

    @contextmanager
    def lock(self):
        with store.lock("ledger"):
            if _unified_holder(self.item_id) is not None:
                raise _Moved
            yield

    def item_events(self, item_id: str | None = None) -> list[dict]:
        events = row_events(store.read_all("ledger"))
        return events if item_id is None else [e for e in events if e["item_id"] == item_id]

    def append_item_event(self, event: dict, expected_seq: int) -> None:
        if event["seq"] != expected_seq + 1:
            raise LedgerError(f"ledger item {event['item_id']} moved on; try again")
        store.append("ledger", _row(event["type"][len("item-"):], event["item_id"], event["seq"],
                                    event["at"], event["fields"]))


def _read_rows() -> list[dict]:
    """The rows of ledger.jsonl for a caller that does not hold its lock.

    A filesystem may show an append in parts. So when a line does not parse, the file is read again under the
    lock, which is free when the append is done.
    """
    try:
        return store.read_all("ledger")
    except ValueError:
        with store.lock("ledger"):
            return store.read_all("ledger")


# ------------------------------------------------------------------ the stores

def _config() -> dict:
    target = store.home() / "config.json"
    config = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    return config if isinstance(config, dict) else {}


def _root_path(root, name: str) -> Path:
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise LedgerError(f"{name} must be an absolute path")
    if not Path(root).is_dir():
        raise LedgerError(f"{name} {root} is not a directory; mount it, or name the directory of the unified ledger")
    return Path(root).resolve()


def _configured_root() -> Path | None:
    section = _config().get("ledger")
    if section is None:
        return None
    return _root_path(section.get("root") if isinstance(section, dict) else None, "config.json ledger.root")


def _binding() -> dict | None:
    """What ledger-root.json says, or None while no item of this state directory is known to be in a unified ledger.

    `before_import`: the item was opened at the root while the root held no item of ledger.jsonl, so the root may
    be the wrong one.
    """
    target = store.home() / BINDING
    try:
        held = json.loads(target.read_text(encoding="utf-8"))
        return {"root": held["root"], "item_id": held["item_id"], "before_import": held.get("before_import") is True}
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError):
        raise LedgerError(f"{target} is not a ledger binding") from None


def _bind(root: Path, item_id: str, before_import: bool = False) -> None:
    """Record that the unified ledger at root holds item_id. Item events are never deleted, so one item is enough.

    Only a binding made `before_import` is ever replaced, and only by one that is not.
    """
    held = _binding()
    if held is not None and (before_import or not held["before_import"]):
        return
    target = store.home() / BINDING
    try:
        _save_json(target, {"v": 1, "root": str(root), "item_id": item_id,
                            **({"before_import": True} if before_import else {})})
    except OSError as exc:
        raise LedgerError(f"cannot write {target}, which guards against a lost ledger.root: {exc}") from None


def _shared_item(rows: dict[str, list[dict]], unified: dict[str, list[dict]]) -> str | None:
    """An item of ledger.jsonl that the unified ledger holds too, or None.

    The same open event on both sides shows it. The same id alone does not: another ledger can have drawn it.
    """
    return next((item_id for item_id, mine in rows.items() if unified.get(item_id, [None])[0] == mine[0]), None)


def _bind_shared(root: Path, rows: dict[str, list[dict]], unified: dict[str, list[dict]]) -> None:
    """Bind to root when it holds an item of ledger.jsonl: the import may have been made without `migrate`."""
    shared = _shared_item(rows, unified)
    if shared is not None:
        _bind(root, shared)


def _bind_written(root: Path, item_id: str) -> None:
    """Bind to root for a write to item_id there.

    While ledger.jsonl holds items, a root that holds none of them may be the wrong one. The binding then says
    `before_import`, and gives way to a root that holds one of them (_bind_shared).
    """
    _bind(root, item_id, before_import=bool(_read_rows()))


def _save_json(target: Path, value: dict) -> None:
    """Replace a JSON file in one step, also across a power cut; its mode stays, and a new file gets 0600."""
    target = target.resolve()  # a config.json that is a link stays one
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if target.exists():
                os.fchmod(handle.fileno(), target.stat().st_mode & 0o777)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        os.unlink(temp)
        raise
    folder = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def unified_root() -> Path | None:
    """The unified ledger root named by config.json `ledger.root` (resolved), or None (the default).

    LedgerError when config.json names none although a unified ledger holds items of this state directory:
    what ledger.jsonl says about them is out of date.
    """
    held = _binding()  # before config.json: `migrate` writes it after config.json
    root = _configured_root()
    if root is None and held is not None:
        raise LedgerError(f"config.json names no ledger.root, but the unified ledger at {held['root']} holds this "
                          f"state directory's items, {held['item_id']} among them; set ledger.root again. "
                          f"To start a new ledger instead, move {store.home() / BINDING} away")
    return root


@contextmanager
def _unified_errors(root: Path):
    try:
        yield
    except LedgerError:
        raise
    except (model.LedgerError, ValueError, OSError) as exc:
        raise LedgerError(f"unified ledger {root}: {exc}") from None


def _unified_ledger(root: Path):
    import ledger_store

    with _unified_errors(root):
        return ledger_store.open_items(root)


def _unified_events(root: Path, rows: dict[str, list[dict]], log=None) -> list[dict]:
    """Every item event of the unified ledger at root; LedgerError when it is not the ledger that holds our items.

    `rows` are the events of ledger.jsonl by item. `log` is the store of that ledger when the caller holds its lock.
    """
    held = _binding()  # before the events: a new item is bound after its event is written
    with _unified_errors(root):
        events = (log or _unified_ledger(root).store).item_events()
    if held is not None and all(event["item_id"] != held["item_id"] for event in events) \
            and not (held["before_import"] and _shared_item(rows, _by_item(events)) is not None):
        raise LedgerError(f"unified ledger {root} does not hold item {held['item_id']}, which this state directory's "
                          f"ledger at {held['root']} holds: the root is wrong or not mounted. Mount it, or set "
                          f"ledger.root in config.json to the ledger that holds the item. To start a new ledger "
                          f"instead, move {store.home() / BINDING} away")
    return events


def _by_item(events: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for event in events:
        grouped.setdefault(event["item_id"], []).append(event)
    return grouped


def _unified_holder(item_id: str | None):
    """The unified ItemLedger when it holds item_id (None: when new items open there), else None."""
    root = unified_root()
    if root is None:
        return None
    unified = _unified_ledger(root)
    with _unified_errors(root):
        return unified if item_id is None or unified.item(item_id) is not None else None


def _write_to_holder(item_id: str | None, write):
    import ledger_core

    unified = _unified_holder(item_id)
    if unified is None:
        try:
            return write(ledger_core.ItemLedger(_Rows(item_id)))
        except _Moved:
            unified = _unified_holder(item_id)
    root = unified.store.root
    if item_id is not None:
        # Before the write, so that a stop in between leaves no change without a binding.
        _bind_written(root, item_id)
        return write(unified)
    after = write(unified)
    _bind_written(root, after["item_id"])  # after the write: the unified ledger must hold the item that is named
    return after


def _write(item_id: str | None, write):
    """Run one ItemLedger write; the kernel's refusals become this module's errors."""
    try:
        return _write_to_holder(item_id, write)
    except model.UnknownItem as exc:
        raise UnknownItem(str(exc)) from None
    except model.ClosedItem as exc:
        raise ClosedItem(str(exc)) from None
    except model.ItemRejected as exc:
        raise LedgerError(str(exc), gate=exc.gate) from None
    except model.LedgerError as exc:  # a store conflict or an unavailable store
        raise LedgerError(f"{type(exc).__name__}: {exc}") from None
    except ValueError as exc:  # the files store's torn line or stale writer, a config refusal
        if isinstance(exc, LedgerError):
            raise
        raise LedgerError(str(exc)) from None


# ------------------------------------------------------------------ the switch to the unified ledger

def migrate(root: str | None = None, keep_unified: list[str] | None = None) -> dict:
    """Move the items of ledger.jsonl into the unified ledger at `root` and make config.json name it.

    `root` may be left out when config.json names it already. The lock of ledger.jsonl and the unified
    ledger's lock are held throughout, so a concurrent write lands before the move and moves along, or waits
    and then goes to the unified ledger. Only what the unified ledger lacks is appended, and ledger.jsonl is
    renamed (ARCHIVE) last, so a run that stopped anywhere is finished by the next one.

    An item that changed on both sides after an earlier import stops the move before any item is written, and
    so do two different items under one id. For the items in `keep_unified` the unified record stands; their
    rows remain in the archive.
    """
    import ledger_import

    source = store.path("ledger")
    with store.lock("ledger"):
        named = _configured_root()
        target = named if root is None else _root_path(root, "the unified ledger root")
        if target is None:
            raise LedgerError("config.json names no ledger.root; name the unified ledger with --root")
        if named not in (None, target):
            raise LedgerError(f"config.json ledger.root is {named} already; items there would be left behind")
        text = source.read_text(encoding="utf-8") if source.exists() else ""
        try:
            rows, skipped = ledger_import.secretary_item_events([line for line in text.split("\n") if line.strip()])
        except model.LedgerError as exc:
            raise LedgerError(f"ledger.jsonl: {exc}") from None
        log = _unified_ledger(target).store
        with _unified_errors(target), log.lock():
            mine_by_item = _by_item(rows)
            unified = _by_item(_unified_events(target, mine_by_item, log))
            if named is not None:  # also when the move is refused below
                _bind_shared(target, mine_by_item, unified)
            kept, conflicts = [], []
            for item_id, mine in mine_by_item.items():
                held = unified.get(item_id, [])
                if held[:len(mine)] == mine:
                    continue
                if held and item_id in (keep_unified or []):
                    kept.append(item_id)
                elif mine[:len(held)] != held:
                    conflicts.append(item_id)
            if conflicts:
                raise LedgerError("changed both in ledger.jsonl and in the unified ledger, or two different items "
                                  f"under one id: {', '.join(conflicts)}; nothing was moved. "
                                  "To let the unified record stand, repeat with "
                                  + " ".join(f"--keep-unified {item_id}" for item_id in conflicts))
            missing = [row for row in rows
                       if row["item_id"] not in kept and row["seq"] > len(unified.get(row["item_id"], []))]
            for event in missing:
                log.append_item_event(event, event["seq"] - 1)
            if named is None:  # before the rename: without either, no place would hold the items
                _save_json(store.home() / "config.json", {**_config(), "ledger": {"root": root}})
            holds = [*unified, *(event["item_id"] for event in missing)]
            if holds:
                _bind(target, holds[0])
            archive = _archive(source) if source.exists() else None
    return {"root": str(target), "events": len(missing), "items": len({event["item_id"] for event in missing}),
            "skipped": skipped, "kept_unified": kept, "archive": archive}


def _archive(source: Path) -> str:
    """Rename ledger.jsonl to the first free archive name; no line is changed or removed."""
    target, number = source.with_name(ARCHIVE), 1
    while target.exists():
        number += 1
        target = source.with_name(f"{ARCHIVE}-{number}")
    os.rename(source, target)
    return str(target)


# ------------------------------------------------------------------ writes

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
    rows = _read_rows()
    taken = {row["item_id"] for row in rows}
    root = unified_root()
    if root is not None:
        try:
            mine_by_item = _by_item(row_events(rows))
        except model.LedgerError as exc:  # a row whose fields the kernel refuses
            raise LedgerError(f"ledger.jsonl: {exc}") from None
        unified = _by_item(_unified_events(root, mine_by_item))
        _bind_shared(root, mine_by_item, unified)
        taken.update(unified)
    for _ in range(64):
        candidate = ids.new("it")
        if candidate not in taken:
            return candidate
    raise LedgerError("no free item id for today")


def open_item(kind: str, title: str, **fields) -> str:
    """Write an `open` event and return the new item id.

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
    _check_row(_row("open", item_id, 1, now, {"kind": kind, "title": title, **fields}))
    _write(None, lambda items: items.open(kind, title, item_id=item_id, at=now, **fields))
    return item_id


def _current(item_id: str) -> dict:
    item = fold().get(item_id)
    if item is None:
        raise UnknownItem(f"no ledger item {item_id}")
    if item["closed"]:
        raise ClosedItem(f"ledger item {item_id} is closed")
    return item


def update(item_id: str, **fields) -> dict:
    """Write an `update` event to an open item and return its folded state."""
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
    now = clock.stamp()
    _check_row(_row("update", item_id, 1, now, fields))
    _write(item_id, lambda items: items.update(item_id, at=now, **fields))
    return fold()[item_id]


def close(item_id: str, reason: str, result_link: str | None = None, state: str = "done",
          seen_at: str | None = None) -> dict:
    """Write a `close` event (state done, or failed) and return the folded item."""
    if state not in ("done", "failed"):
        raise LedgerError(f"a closed item is done or failed, not {state!r}")
    _current(item_id)
    now = clock.stamp()
    fields = _clean({"state": state, "close_reason": reason, "result_link": result_link or None,
                     "seen_at": seen_at or None})
    _check_row(_row("close", item_id, 1, now, fields))
    _write(item_id, lambda items: items.close(item_id, reason, state=state, at=now,
                                              result_link=fields.get("result_link"),
                                              seen_at=fields.get("seen_at")))
    return fold()[item_id]


def mark_seen(item_id: str) -> dict:
    """The owner saw a finished item: it leaves the board's done column (board.md).

    The one event allowed after a close is `seen`; it changes no state.
    """
    item = fold().get(item_id)
    if item is None:
        raise UnknownItem(f"no ledger item {item_id}")
    if not item["closed"]:
        raise LedgerError(f"ledger item {item_id} is not finished yet")
    now = clock.stamp()
    _write(item_id, lambda items: items.seen(item_id, at=now))
    return fold()[item_id]


# ------------------------------------------------------------------ reads

def fold(events: list[dict] | None = None) -> dict[str, dict]:
    """Current state of every item: item_id -> fields plus opened_at, updated_at, closed.

    `events` are rows of ledger.jsonl (version 1 or 2); without them the ledger is read:
    ledger.jsonl, then the unified ledger when config.json names one, whose items win. LedgerError
    names the items when ledger.jsonl holds a change to them that the unified ledger lacks, or
    another item under the same id.
    Rows the fold ignores (after a close, for unknown items) are skipped, so a
    hand-edited file is read safely.
    """
    rows = _read_rows() if events is None else events  # before config.json: `migrate` renames it last
    try:
        row_log = row_events(rows)
        items = model.project_items(row_log)
    except model.LedgerError as exc:  # a row whose fields the kernel refuses
        raise LedgerError(f"ledger.jsonl: {exc}") from None
    root = unified_root() if events is None else None
    if root is None:
        return items
    mine_by_item = _by_item(row_log)
    unified_log = _unified_events(root, mine_by_item)
    unified = _by_item(unified_log)
    _bind_shared(root, mine_by_item, unified)
    # The import copies events as they are, so every row must be in the unified ledger, from the open on.
    hidden = [item_id for item_id, mine in mine_by_item.items()
              if item_id in unified and unified[item_id][:len(mine)] != mine]
    if hidden:
        raise LedgerError("ledger.jsonl holds changes that the unified ledger lacks, or another item under the same "
                          f"id: {', '.join(hidden)}; move them with: deskstack ledger migrate")
    with _unified_errors(root):
        items.update(model.project_items(unified_log))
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


def redirect_foreign_decisions() -> list[dict]:
    """GT26 for items already in the ledger: a pending decision whose decider is
    someone else leaves the owner's list.

    Each such item is closed as superseded and replaced, through `open_item`, by
    a `reply_needed` item waiting on the decider (a request to draft). Returns
    [{"from": old id, "to": new id, "decider": person id}].
    """
    moved = []
    for item in list(fold().values()):
        if item["closed"] or item.get("kind") != "decision_pending" or item.get("decider") in (None, SELF):
            continue
        new_id = open_item("decision_pending", item["title"], decider=item["decider"],
                           options=item.get("options"), due=item.get("due"),
                           source=item.get("source"), links=item.get("links"),
                           seen_at=item.get("seen_at"))
        close(item["item_id"], "superseded", result_link=f"ledger:{new_id}")
        moved.append({"from": item["item_id"], "to": new_id, "decider": item["decider"]})
    return moved


def _thread_of(connector, item: dict) -> str | None:
    source = item.get("source") or {}
    if source.get("kind") == "record":
        record = connector.get(source["ref"])
        if record and record.get("data", {}).get("thread_id"):
            return record["data"]["thread_id"]
    return None


def recheck_awaiting(connector) -> list[dict]:
    """Read the source again for every open `awaiting_reply` item (principle 22).

    A message from the counterpart in the same thread, after the item's
    `since`, closes the item as `reply_received` with a link to the reply.
    Every item checked gets `seen_at` = now, so the owner sees when it was read.
    Returns [{"item_id", "reply": record id or None, "seen_at"}].

    A reply found in a partial read closes its item too. When a partial read
    shows no reply, the item stays as it is, `seen_at` keeps its last value and
    the row has `unread` with the connector's reason.
    """
    from deskstack.connectors.base import ConnectorIncomplete, ConnectorUnavailable, Query

    now = clock.stamp()
    checked = []
    for item in list(fold().values()):
        if item["closed"] or item.get("kind") != "awaiting_reply":
            continue
        records, unread = [], None
        since = clock.parse(item.get("since") or item["opened_at"])
        try:
            thread = _thread_of(connector, item)
            if thread and item.get("counterpart"):
                # Without `since` the connector could not tell that its read began after the question.
                records = connector.list(Query(since=since, thread_id=thread, person_ids=(item["counterpart"],)))
        except ConnectorIncomplete as exc:
            records, unread = exc.records, exc.reason
        except ConnectorUnavailable as exc:
            unread = exc.reason
        reply = next((r for r in records if clock.parse(r["at"]) > since
                      and r.get("people", {}).get("from", {}).get("person_id") == item["counterpart"]), None)
        if reply:
            link = next((l["url"] for l in reply.get("links", []) if l.get("rel") == "self"), reply["id"])
            close(item["item_id"], "reply_received", result_link=link, seen_at=now)
        elif unread:
            checked.append({"item_id": item["item_id"], "reply": None, "seen_at": item.get("seen_at"),
                            "unread": unread})
            continue
        else:
            update(item["item_id"], seen_at=now)
        checked.append({"item_id": item["item_id"], "reply": reply["id"] if reply else None, "seen_at": now})
    return checked


def note_awaiting(counterpart: str, title: str, due: str, source: dict,
                  links: list[str] | None = None) -> str:
    """The owner says they await `counterpart` until `due`: one item per counterpart.

    An open `awaiting_reply` item for the same person is updated (due, source,
    links) rather than duplicated; otherwise a new item is opened. Returns the id.
    """
    now = clock.stamp()
    for item in fold().values():
        if not item["closed"] and item.get("kind") == "awaiting_reply" and item.get("counterpart") == counterpart:
            merged = list(links or []) + [l for l in item.get("links", []) if l not in (links or [])]
            update(item["item_id"], due=due, source=source, links=merged[:5] or None, seen_at=now)
            return item["item_id"]
    return open_item("awaiting_reply", title, counterpart=counterpart, due=due, source=source,
                     links=links, seen_at=now, next_action="none")


WEEKDAYS = {"月": 0, "火": 1, "水": 2, "木": 3, "金": 4, "土": 5, "日": 6}


def due_from_phrase(text: str, now: datetime | None = None, hour: int = 18) -> str | None:
    """"金曜まで" -> the coming Friday at 18:00; "来週水曜まで" -> Wednesday of next week.

    Returns None when the text names no weekday; the caller asks instead of guessing.
    """
    now = now or clock.now()
    for name, weekday in WEEKDAYS.items():
        if f"{name}曜" not in text:
            continue
        if "来週" in text:
            start = now - timedelta(days=now.weekday()) + timedelta(days=7)
            day = start + timedelta(days=weekday)
        else:
            day = now + timedelta(days=(weekday - now.weekday()) % 7)
        return clock.stamp(day.replace(hour=hour, minute=0, second=0, microsecond=0))
    return None
