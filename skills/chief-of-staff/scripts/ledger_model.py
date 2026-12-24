#!/usr/bin/env python3
"""Pure domain model of the Chief of Staff ledger (ledger design sections 4.1, 5.2 and 6.2).

Nothing here does I/O. The module holds the closed event enum, the COMMAND_FIELDS registry, the state
machine, the reducer that turns events into today's task.json projection, the invariant predicates the
planner checks, the item keys of the single-table layout and the closed error set of the storage seam.

The projection is today's task.json dict, key order included: the reducer applies operations with the same
dict semantics tasks.py uses (a set keeps an existing key's position, a new key goes last, a removal drops
it), so render_task(project(events)) is byte-identical to the file tasks.py would have saved.
"""

import copy
import hashlib
import json
import re

# Copied from tasks.py:57-67 and checked equal by test_ledger_model.py; tasks.py keeps its own copy until
# the M9 authority flip moves callers here (design section 13).
TRANSITIONS = {
    "queued": {"needs-user", "cancelled"},
    "starting": {"running", "reviewing", "retry", "needs-user", "cancelled"},
    "running": {"reviewing", "retry", "needs-user", "cancelled"},
    "reviewing": {"accepted", "retry", "needs-user", "cancelled"},
    "retry": {"needs-user", "cancelled"},
    "needs-user": {"starting", "running", "reviewing", "retry", "cancelled"},
    "accepted": set(),
    "cancelled": set(),
}
TERMINAL = frozenset({"accepted", "cancelled"})
LIVE_STATES = frozenset({"starting", "running", "reviewing"})
# tasks.py:3504 reserves a new attempt only from these states, and the reservation moves the task to starting.
RESERVE_FROM = frozenset({"queued", "retry", "needs-user"})

TASK_ID = re.compile(r"[a-f0-9]{16}")
SHA256 = re.compile(r"[a-f0-9]{64}")
EVENT_PAYLOAD_LIMIT = 64 * 1024      # D0:382
ENVELOPE_LIMIT = 16 * 1024
INBOX_TEXT_LIMIT = 1200
CHECKLIST_LIMIT = 32 * 1024
HOOK_STATE_LIMIT = 64 * 1024

# Closed event enum (D0:271-273): one member per ledger command, plus imported and imported-entry for the
# migration. The quota-*, policy-* and placement-* families are spelled out with tasks.py's command names.
EVENT_TYPES = frozenset({
    "created", "imported", "imported-entry",
    "attempt", "bind", "worker-open", "worker-start", "update", "observe", "receive", "check", "accepted",
    "reported", "pr", "pr-closed", "merged", "handoff", "criteria", "wait-on", "extend", "settle",
    "linear-attach", "linear-sync",
    "quota", "quota-interrupt", "quota-clear", "quota-resolve",
    "policy-question", "policy-release", "policy-scan", "policy-dialog",
    "placement-prune",
    "mirror", "save",
    "repath",
})

ALWAYS_FIELDS = frozenset({"updated_at"})
# Top-level task fields each event type may touch. `history` is never a field of an operation: the reducer
# appends event.history, so history is append-only by construction. created and imported set whole tasks.
# The per-command sets below are this module's reading of tasks.py's commands [推測 for the commands the M3
# planner does not build itself]; M9 re-derives them from tasks.py's mutation tests before callers move here.
TASK_FIELDS = frozenset({
    "id", "owner", "topic", "cwd", "scope", "acceptance", "state", "max_attempts", "attempts", "history",
    "fresh_worker", "contract", "created_at", "last_report", "report_pending", "updated_at", "envelope",
    "envelope_sha256", "envelope_receipt", "linear", "quota_policy", "legacy_reason", "source_cwd",
    "workspace_mode", "origin", "lineage", "denied_operations", "violating_workers", "pr", "slug",
    "task_kind", "workspace_receipt", "quota_selection_history", "worker_settled", "quota_selection",
    "envelope_deferred", "interruption_inspections", "hc_start_recoveries", "budget_extension",
})
ANY_FIELD = None  # imported copies whatever fields the frozen task.json holds
_ENVELOPE = {"envelope", "envelope_sha256", "envelope_receipt", "envelope_deferred", "worker_settled"}
COMMAND_FIELDS = {
    "created": TASK_FIELDS,
    "imported": ANY_FIELD,
    # The rest of an imported snapshot: history entries, and the entries of a list field that the seq 1 event left
    # empty to stay under EVENT_PAYLOAD_LIMIT (snapshot_changes). validate_event allows only appends here.
    "imported-entry": ANY_FIELD,
    "attempt": frozenset({"attempts", "state", "lineage", "slug", "quota_selection",
                          "quota_selection_history"} | _ENVELOPE),
    "bind": frozenset({"attempts"}),
    "worker-open": frozenset({"attempts"}),
    "worker-start": frozenset({"attempts"}),
    "update": frozenset({"state", "report_pending", "worker_settled", "attempts"}),
    "accepted": frozenset({"state", "report_pending", "worker_settled", "attempts", "envelope_deferred"}),
    "observe": frozenset({"attempts"}),
    "receive": frozenset({"attempts"} | _ENVELOPE),
    "check": frozenset({"attempts"}),
    "reported": frozenset({"report_pending", "last_report"}),
    "pr": frozenset({"pr"}),
    "pr-closed": frozenset({"pr"}),
    "merged": frozenset({"pr"}),
    "handoff": frozenset({"owner"}),
    "criteria": frozenset({"acceptance", "attempts"}),
    "wait-on": frozenset({"attempts"}),
    "extend": frozenset({"max_attempts", "budget_extension"}),
    "settle": frozenset({"worker_settled", "attempts"}),
    "linear-attach": frozenset({"linear"}),
    "linear-sync": frozenset({"linear"}),
    "quota": frozenset({"quota_selection", "quota_selection_history", "quota_policy", "attempts"}),
    "quota-interrupt": frozenset({"quota_selection", "attempts", "interruption_inspections"}),
    "quota-clear": frozenset({"quota_selection", "attempts"}),
    "quota-resolve": frozenset({"quota_selection", "quota_selection_history", "attempts"}),
    "policy-question": frozenset({"denied_operations", "violating_workers", "attempts"}),
    "policy-release": frozenset({"denied_operations", "violating_workers", "attempts"}),
    "policy-scan": frozenset({"denied_operations", "violating_workers", "attempts"}),
    "policy-dialog": frozenset({"denied_operations", "violating_workers", "attempts"}),
    "placement-prune": frozenset({"attempts", "hc_start_recoveries"}),
    # M6 dual write: the change a files write made, computed by the client from the task.json bytes it wrote.
    # Files are authoritative in dual mode, so the event may touch any field; history stays append-only.
    "mirror": ANY_FIELD,
    # M9: the same change, committed before the files are written. ledger_core.plan_save checks the lease, the
    # owner, the seq and the transition (save_violation); the field set stays tasks.py's.
    "save": ANY_FIELD,
    # The ledger's move to its new place. The event carries no changes: its `repath` key says which rewrite the reducer
    # computes (repath_task), so it stays small and names no text of its own.
    "repath": frozenset(),
}
FILES_WRITE_EVENTS = frozenset({"mirror", "save"})   # events that carry one whole tasks.py write
# Event types allowed to change `state`, and how (design 6.2, per-task state machine).
STATE_RULES = {
    "update": {state: targets - {"accepted"} for state, targets in TRANSITIONS.items()},
    "accepted": {state: {"accepted"} for state, targets in TRANSITIONS.items() if "accepted" in targets},
    "attempt": {state: {"starting"} for state in RESERVE_FROM},
}
OP_KINDS = ("set", "remove", "append")

# Shapes that must never enter the ledger (design 9.5). The value is never echoed: SecretDetected names
# only the field.
SECRET_PATTERNS = (
    re.compile(r"AKIA[0-9A-Z]{16}"), re.compile(r"ASIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{36}"), re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"), re.compile(r"xox[abpors]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


class LedgerError(Exception):
    """Base of the closed error set of the storage seam (design 4.2)."""


class Conflict(LedgerError):
    """HTTP 409: the caller's expected_seq (or another compare-and-swap input) is stale."""

    def __init__(self, current_seq, reason="conflict"):
        super().__init__(f"{reason}: current seq {current_seq}")
        self.current_seq = current_seq
        self.reason = reason


class Rejected(LedgerError):
    """HTTP 422: the command breaks a rule; the text is today's ValueError message."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class SecretDetected(Rejected):
    """HTTP 422 naming the field that looked like a secret, never its value."""

    def __init__(self, field):
        super().__init__(f"secret-shaped value in {field}")
        self.field = field


class Unavailable(LedgerError):
    KINDS = ("network", "credentials_expired", "throttled", "busy", "region", "unconfigured")

    def __init__(self, kind, detail=""):
        if kind not in self.KINDS:
            raise ValueError(f"unknown Unavailable kind: {kind}")
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# A controller id `<endpoint>#<pane>` whose endpoint is `<session>` or `<session>/...` belongs to that role
# session; any other id (`hc:<name>#<pane>`, `/socket/path#<pane>`) to the legacy controller host. The same
# rule as lambda_handler.Caller.owns (QUALIFIED_ENDPOINT there; test_ledger_mirror checks they agree).
QUALIFIED_ENDPOINT = re.compile(r"([A-Za-z0-9+=,.@_-]{2,64})(?:/.*)?", re.S)


def controller_session(owner):
    """The role session a controller id belongs to: its qualifying session name, or None for the legacy host.
    The kernel's mirror command uses it to keep a mirror inside the caller's own controllers."""
    endpoint = owner.rpartition("#")[0] or owner
    qualified = QUALIFIED_ENDPOINT.fullmatch(endpoint)
    return qualified.group(1) if qualified else None


def task_digest(task):
    """sha256 of a task's canonical JSON: the dual-write mirror's compare-and-swap value (key order aside)."""
    return hashlib.sha256(canonical(task).encode("utf-8")).hexdigest()


def event_doc(event):
    """An event as stored: compact JSON that keeps key order, so replay reproduces tasks.py's key order
    in nested objects too. Use canonical() only for digests and comparisons."""
    return json.dumps(event, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def render_task(projection):
    """Today's task.json bytes (tasks.py save_task: json.dump indent=2, ensure_ascii=False, newline)."""
    return (json.dumps(projection, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def scan_secrets(value, field="payload"):
    """Raise SecretDetected for the first secret-shaped string inside value."""
    if isinstance(value, str):
        if any(pattern.search(value) for pattern in SECRET_PATTERNS):
            raise SecretDetected(field)
    elif isinstance(value, dict):
        for key, item in value.items():
            scan_secrets(item, f"{field}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            scan_secrets(item, f"{field}[{index}]")


# ---------------------------------------------------------------------------------------------------------
# Events and the reducer

def make_event(event_type, task_id, seq, *, request_id, actor, at, changes=(), history=(), refs=(), repath=None):
    event = {"type": event_type, "task_id": task_id, "seq": seq, "request_id": request_id, "actor": actor,
             "at": at, "history": list(history), "changes": list(changes), "refs": list(refs)}
    if repath is not None:
        event["repath"] = dict(repath)
    validate_event(event)
    return event


def validate_event(event):
    if event.get("type") not in EVENT_TYPES:
        raise Rejected(f"unknown event type: {event.get('type')!r}")
    if not isinstance(event.get("task_id"), str) or not TASK_ID.fullmatch(event["task_id"]):
        raise Rejected("invalid task ID")
    if type(event.get("seq")) is not int or event["seq"] < 1:
        raise Rejected("event seq must be a positive integer")
    allowed = COMMAND_FIELDS[event["type"]]
    allowed = None if allowed is ANY_FIELD else allowed | ALWAYS_FIELDS
    for op in event.get("changes", []):
        if event["type"] in FILES_WRITE_EVENTS and isinstance(op, dict) and op.get("op") == "order":
            # M6: files key order is part of the task.json bytes; only a whole files write may restate it.
            if op.get("path") != [] or not isinstance(op.get("value"), list) or not all(
                    isinstance(key, str) for key in op["value"]):
                raise Rejected("an order change names every top-level key")
            continue
        if not isinstance(op, dict) or op.get("op") not in OP_KINDS:
            raise Rejected("event change must be a set, remove or append operation")
        path = op.get("path")
        if not isinstance(path, list) or not path or not isinstance(path[0], str):
            raise Rejected("event change path must start with a task field")
        if allowed is not None and path[0] not in allowed:
            raise Rejected(f"{event['type']} may not change {path[0]}")
        if event["type"] == "imported-entry" and (op["op"] != "append" or len(path) != 1):
            raise Rejected("an imported-entry change appends to a top-level list field")
        if path[0] == "history" and not (event["type"] in {"created", "imported"} and op == {
                "op": "set", "path": ["history"], "value": []}):
            raise Rejected("history is append-only")
    if not isinstance(event.get("history"), list):
        raise Rejected("event history must be a list")
    if event["type"] == "repath":
        problem = repath_problem(event.get("repath"))
        if problem or event.get("changes") or event["history"]:
            raise Rejected(problem or "a repath carries no changes and no history")
    elif "repath" in event:
        raise Rejected(f"{event['type']} may not carry a repath")
    if len(event_doc(event).encode("utf-8")) > EVENT_PAYLOAD_LIMIT:
        raise Rejected(f"event payload exceeds {EVENT_PAYLOAD_LIMIT} bytes; store it as a blob reference")
    return event


def _walk(document, path):
    node = document
    for step in path[:-1]:
        node = node[step]
    return node, path[-1]


def apply_changes(projection, changes):
    result = copy.deepcopy(projection)
    for op in changes:
        if op["op"] == "order":
            if sorted(op["value"]) != sorted(result) or len(set(op["value"])) != len(op["value"]):
                raise Rejected("an order change must name each task field once")
            result = {key: result[key] for key in op["value"]}
            continue
        try:
            parent, last = _walk(result, op["path"])
            if op["op"] == "set":
                if isinstance(parent, list) and last == len(parent):
                    parent.append(copy.deepcopy(op["value"]))
                else:
                    parent[last] = copy.deepcopy(op["value"])
            elif op["op"] == "remove":
                if isinstance(parent, dict):
                    parent.pop(last, None)
                else:
                    del parent[last]
            else:
                target = parent[last]
                if not isinstance(target, list):
                    raise Rejected("append needs a list")
                target.append(copy.deepcopy(op["value"]))
        except (KeyError, IndexError, TypeError) as error:
            raise Rejected(f"event change does not fit the task: {op['path']}") from error
    return result


def apply(projection, event):
    """Pure reducer: projection after event. The empty projection is {}."""
    validate_event(event)
    if event["type"] in {"created", "imported"}:
        if projection:
            raise Rejected("a task is created once")
    elif not projection:
        raise Rejected("unknown task")
    if event["type"] == "repath":
        change = event["repath"]
        result, _inverse_skip = repath_task(projection, change["home"], change["direction"], change["skip"])
        # Checked on every replay too: a later edit of repath_task must not change a stored task without a word.
        if task_digest(result) != change["after_sha256"]:
            raise Rejected("the repath does not give the task named by after_sha256")
        return result
    result = apply_changes(projection, event["changes"])
    if event["history"]:
        if "history" not in result:
            raise Rejected("history must be initialised by created or imported")
        result["history"].extend(copy.deepcopy(event["history"]))
    return result


def project(events):
    projection = {}
    for expected, event in enumerate(sorted(events, key=lambda row: row["seq"]), 1):
        if event["seq"] != expected:
            raise Rejected(f"event log has a gap at seq {expected}")
        projection = apply(projection, event)
    return projection


# The ledger's place before and after its move, below the owner's home (ledger_store.LEGACY_ROOT and LEDGER_ROOT;
# test_ledger_repath checks they agree). Stored repath events are replayed with these: never change them.
REPATH_OLD = "/.local/state/chief-of-staff"
REPATH_NEW = "/.local/state/deskstack/ledger"
REPATH_DIRECTIONS = {"forward": (REPATH_OLD, REPATH_NEW), "reverse": (REPATH_NEW, REPATH_OLD)}
REPATH_KEYS = frozenset({"home", "direction", "skip", "before_sha256", "after_sha256"})
REPATH_HOME = re.compile(r"(?:/(?!\.{1,2}(?:/|\Z))[A-Za-z0-9._@+-]+)+")   # absolute, without "." and ".." parts


def repath_problem(change):
    """None, or why change is not the payload of a repath: exactly REPATH_KEYS, each of its type."""
    if not isinstance(change, dict) or set(change) != REPATH_KEYS:
        return "a repath is {" + ", ".join(sorted(REPATH_KEYS)) + "}"
    home, direction, skip = change["home"], change["direction"], change["skip"]
    if not isinstance(home, str) or not REPATH_HOME.fullmatch(home):
        return "a repath needs the absolute path of a home directory"
    if not isinstance(direction, str) or direction not in REPATH_DIRECTIONS:
        return "a repath goes forward or reverse"
    if not isinstance(skip, list) or any(type(number) is not int or number < 0 for number in skip) or any(
            low >= high for low, high in zip(skip, skip[1:])):
        return "a repath's skip is an ascending list of occurrence numbers"
    for name in ("before_sha256", "after_sha256"):
        if not isinstance(change[name], str) or not SHA256.fullmatch(change[name]):
            return f"a repath needs {name}"
    return None


def repath_task(task, home, direction, skip=()):
    """(the task with the ledger's place exchanged, the skip of the exact inverse).

    Every string value, history included, that names the place the direction starts from, as `<home><place>` or
    `~<place>`, names the other place afterwards. A longer name (`chief-of-staff-v2`, `chief-of-staff.bak`), another
    home and a path that only ends in home are left, and so are dict keys. skip holds the numbers of the occurrences
    to leave, counted from 0 in document order over the occurrences of the starting place.

    A task can name both places before the rewrite, and afterwards the two kinds look alike. The second result tells
    them apart: the numbers, among the occurrences of the other place afterwards, of those that this call did not
    write. repath_task(result, home, <the other direction>, <that list>) gives the first task back byte for byte."""
    source, target = REPATH_DIRECTIONS[direction]
    # The same boundaries hold for both places, so an occurrence keeps its number through the rewrite.
    places = re.compile(r"(?<![A-Za-z0-9_.-])(" + re.escape(home) + r"|~)(" + re.escape(REPATH_OLD) + "|"
                        + re.escape(REPATH_NEW) + r")(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])")
    left, kept, seen, written = set(skip), [], 0, 0

    def exchange(match):
        nonlocal seen, written
        if match[2] == source:
            seen += 1
            if seen - 1 in left:
                return match[0]
        else:
            kept.append(written)
        written += 1
        return match[1] + target

    def walk(value):
        if isinstance(value, str):
            return places.sub(exchange, value) if REPATH_OLD in value or REPATH_NEW in value else value
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    result = walk(task)
    if left and max(left) >= seen:
        raise Rejected("a repath's skip names an occurrence that is not there")
    return result, kept


def diff_ops(before, after, path=()):
    """Compact set/remove/append operations that turn before into after under the reducer's dict rules.

    Lists that only grew become appends; dicts recurse key by key, unless their shared keys changed order,
    in which case the whole dict is set so the projection keeps tasks.py's key order."""
    if isinstance(before, dict) and isinstance(after, dict):
        shared_before = [key for key in before if key in after]
        shared_after = [key for key in after if key in before]
        if shared_before != shared_after:
            return [{"op": "set", "path": list(path), "value": after}]
        ops = [{"op": "remove", "path": [*path, key]} for key in before if key not in after]
        for key, value in after.items():
            if key not in before:
                ops.append({"op": "set", "path": [*path, key], "value": value})
            elif before[key] != value or type(before[key]) is not type(value):
                ops.extend(diff_ops(before[key], value, (*path, key)))
        return ops
    if isinstance(before, list) and isinstance(after, list) and path:
        if after[:len(before)] == before:
            return [{"op": "append", "path": list(path), "value": value} for value in after[len(before):]]
        if len(after) == len(before):
            ops = []
            for index, (old, new) in enumerate(zip(before, after)):
                if old != new or type(old) is not type(new):
                    ops.extend(diff_ops(old, new, (*path, index)))
            return ops
    return [{"op": "set", "path": list(path), "value": after}]


def task_changes(before, after):
    """(changes, new history entries) of one event; history must only grow."""
    old_history, new_history = before.get("history", []), after.get("history", [])
    if new_history[:len(old_history)] != old_history:
        raise Rejected("history is append-only")
    strip = lambda document: {key: value for key, value in document.items() if key != "history"}
    if not before:
        changes = [{"op": "set", "path": [key], "value": [] if key == "history" else value}
                   for key, value in after.items()]
        return changes, list(new_history)
    return diff_ops(strip(before), strip(after)), new_history[len(old_history):]


SNAPSHOT_BUDGET = EVENT_PAYLOAD_LIMIT - 4096   # the changes of one snapshot event; the rest is the event's envelope


def snapshot_changes(task, budget=SNAPSHOT_BUDGET):
    """(changes of the seq 1 `imported` event, [changes of each `imported-entry` event that follows it]) for a task.

    Seq 1 sets every field in the task's key order, with history empty: the caller adds the history entries. When
    seq 1 would exceed budget, it starts the largest list fields empty, largest first, until it fits, and their
    entries follow as appends in as few events as fit. A long quota_selection_history is one such field. The live
    commands grow these lists by appends too (diff_ops). A field that is not a list, or a single entry, larger than
    budget stays in place, and make_event refuses the event that holds it."""
    def size(value):
        return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    snapshot = {key: [] if key == "history" else value for key, value in task.items()}
    first = [{"op": "set", "path": [key], "value": value} for key, value in snapshot.items()]
    over = size(first) - budget
    deferred = []
    for key in sorted((key for key, value in snapshot.items() if key != "history" and isinstance(value, list)
                       and value), key=lambda key: (-size(snapshot[key]), key)):
        if over <= 0:
            break
        over -= size(snapshot[key]) - size([])
        deferred.append(key)
    parts, chunk, used = [], [], size([])
    for key in deferred:
        for entry in snapshot[key]:
            op = {"op": "append", "path": [key], "value": entry}
            if chunk and used + 1 + size(op) > budget:
                parts.append(chunk)
                chunk, used = [], size([])
            used += size(op) + (1 if chunk else 0)
            chunk.append(op)
    if chunk:
        parts.append(chunk)
    first = [{"op": "set", "path": [key], "value": [] if key in deferred else value} for key, value in snapshot.items()]
    return first, parts


def mirror_changes(before, after):
    """(changes, history) of a mirror event: they turn before into after with after's exact key order.

    task_changes appends new keys at the end of a dict and rewrites a nested dict only when its shared keys
    changed order. tasks.py can also move a key (pop, then set) or insert one between others, and key order
    is part of the task.json bytes. So the result is replayed here: a top-level field that does not come out
    with the same bytes is set whole (a set keeps an existing key's place), and a top-level order that still
    differs gets one closing `order` change, which only FILES_WRITE_EVENTS may carry (validate_event)."""
    changes = []
    shared = [key for key in after if key in before]
    if [key for key in before if key in after] != shared:
        order = shared + [key for key in before if key not in after]
        changes.append({"op": "order", "path": [], "value": order})
        before = {key: before[key] for key in order}
    more, history = task_changes(before, after)
    changes += more
    trial = apply_changes(before, more)
    trial["history"] = list(before.get("history") or []) + list(history)
    for key, value in after.items():
        if key != "history" and key in trial and json.dumps(trial[key], ensure_ascii=False) != json.dumps(
                value, ensure_ascii=False):
            changes.append({"op": "set", "path": [key], "value": value})
            trial[key] = value
    if list(trial) != list(after):
        changes.append({"op": "order", "path": [], "value": list(after)})
        trial = {key: trial[key] for key in after}
    if render_task(trial) != render_task(after):
        raise Rejected("the files write cannot be expressed as one mirror change")
    return changes, history


def mirror_task_violation(task):
    """None, or why the service cannot hold a mirrored task: a field that HEAD, the owned indices or the pane
    and Linear sentinels are derived from (head_attrs, owned_index, ledger_core._pane_ops / _linear_ops) has
    a shape tasks.py never writes. A mirror may set any field (COMMAND_FIELDS["mirror"] is ANY_FIELD), so the
    kernel checks the result here and refuses it (422) instead of failing while it derives the items (500).
    Only those fields are checked, and only as loosely as the derivation needs."""
    def text(value):
        return value is None or isinstance(value, str)

    def list_of_dicts(value):
        return value is None or (isinstance(value, list) and all(isinstance(item, dict) for item in value))

    if not isinstance(task.get("owner"), str) or not task["owner"]:
        return "a mirrored task needs a controller owner"
    for name in ("id", "state", "topic", "updated_at"):
        if not text(task.get(name)):
            return f"a mirrored task's {name} must be a string"
    if not isinstance(task.get("last_report"), (dict, type(None))) or not text((task.get("last_report") or {}).get("at")):
        return "a mirrored task's last_report must be an object with a string at"
    if not isinstance(task.get("history"), list) or not list_of_dicts(task["history"]):
        return "a mirrored task's history must be a list of objects"
    if not list_of_dicts(task.get("attempts")):
        return "a mirrored task's attempts must be a list of objects"
    for attempt in task.get("attempts") or []:
        if type(attempt.get("number")) is not int or not text(attempt.get("pane")):
            return "a mirrored attempt needs an integer number and a string pane"
        if not list_of_dicts(attempt.get("checks")) or any("id" not in check for check in attempt.get("checks") or []):
            return "a mirrored attempt's checks must be objects with an id"
    if not list_of_dicts(task.get("pr")):
        return "a mirrored task's pr must be a list of objects"
    for entry in task.get("pr") or []:
        if not (isinstance(entry.get("url"), str) and isinstance(entry.get("repo"), str)
                and type(entry.get("number")) is int):
            return "a mirrored pull request needs a url, a repo and an integer number"
    linear = task.get("linear")
    if not isinstance(linear, (dict, type(None))) or ((linear or {}).get("child") and not (
            isinstance(linear["child"], str) and isinstance(linear.get("parent"), str))):
        return "a mirrored task's linear must be an object with string child and parent"
    origin = task.get("origin")
    if origin and not (isinstance(origin, dict) and "request_key" in origin and "action_id" in origin):
        return "a mirrored task's origin must name its request_key and action_id"
    return None


# ---------------------------------------------------------------------------------------------------------
# Invariant predicates (per task). Each returns None or today's message.

def transition_violation(event_type, before, after):
    old, new = before.get("state"), after.get("state")
    if event_type in {"created", "imported", "imported-entry"} or old == new:
        return None
    rule = STATE_RULES.get(event_type)
    if rule is None:
        return f"{event_type} may not change state"
    if new not in rule.get(old, set()):
        if event_type == "attempt":
            return "reconcile the existing attempt before reserving another"
        return f"invalid transition: {old} -> {new}"
    return None


def save_violation(before, after):
    """None, or why one save may not take the task from before to after (the per-task rules of the commands).

    A save carries any tasks.py command, so the state rule is the union of STATE_RULES: a step of TRANSITIONS,
    or a reservation, which moves a task from RESERVE_FROM to starting and adds exactly one attempt within the
    task's budget. attempts_violation binds every save, and a step to accepted passes save_acceptance_violation.
    A new task (before is {}) starts queued without attempts, as tasks.py `new` writes it."""
    old, new = before.get("state"), after.get("state")
    held, kept = before.get("attempts") or [], after.get("attempts") or []
    reserving = new == "starting" and old in RESERVE_FROM and len(kept) > len(held)
    if not before:
        if new != "queued":
            return f"a new task starts queued, not {new}"
    elif not (old == new or reserving or new in TRANSITIONS.get(old, set())):
        return f"invalid transition: {old} -> {new}"
    problem = attempts_violation("attempt" if reserving else "save", {"attempts": held}, {"attempts": kept})
    if problem:
        return problem
    if reserving and len(kept) > before["max_attempts"]:
        return "attempt budget exhausted over request lineage; explicit user extension required"
    if new == "accepted" and old != new:
        return save_acceptance_violation(before, after)
    return None


def attempts_violation(event_type, before, after):
    old, new = before.get("attempts", []), after.get("attempts", [])
    if event_type in {"created", "imported", "imported-entry"}:
        return None
    if len(new) < len(old):
        return "attempts are never removed"
    if [a.get("number") for a in new[:len(old)]] != [a.get("number") for a in old]:
        return "attempt numbers never change"
    added = new[len(old):]
    if added and event_type != "attempt":
        return "only attempt reserves an attempt"
    if len(added) > 1:
        return "one attempt per reservation"
    for index, attempt in enumerate(added, len(old) + 1):
        if attempt.get("number") != index:
            return "attempt numbers must be contiguous"
    return None


def owner_violation(event_type, before, after):
    if event_type in {"created", "imported", "handoff"}:
        return None
    if before.get("owner") != after.get("owner"):
        return "only handoff changes the owner"
    if before.get("id") != after.get("id"):
        return "the task ID never changes"
    return None


def linear_violation(event_type, before, after):
    old, new = before.get("linear") or {}, after.get("linear") or {}
    if event_type in {"created", "imported"}:
        return None
    if old and (old.get("child"), old.get("parent")) != (new.get("child"), new.get("parent")):
        return "Linear identifiers are already attached"
    return None


def require_passing_check(attempt, check_id, receipt):
    """tasks.py:1085-1098: envelope-v1 acceptance cites the latest check recorded after the receipt."""
    checks = attempt.get("checks") or []
    if not checks:
        return "acceptance requires a check recorded for this attempt; run `check` first"
    latest = checks[-1]
    if not receipt or latest.get("envelope_receipt") != receipt:
        return "record a check after receiving the current envelope"
    if latest.get("exit_status") != 0:
        return ("the latest recorded check failed (exit " + str(latest.get("exit_status")) +
                "); fix and record a new check")
    if check_id != latest.get("id"):
        return "pass --check with the ID printed by the latest `check` call"
    return None


def acceptance_violation(task, check_id, *, waived=False, verified=(), unchecked=False):
    """None, or why an envelope-v1 task may not be accepted. The accepted command and a save share this rule.

    verified names unverified criteria that count as passed, and unchecked lifts the need for a check: the
    exemptions of save_acceptance_violation. An owner waiver still needs a received envelope."""
    envelope = task.get("envelope") or {}
    if not envelope:
        return "acceptance requires a received envelope"
    if waived:
        return None
    if envelope.get("status") != "done" or not all(
            c.get("status") == "pass" or (c.get("status") == "unverified" and c.get("criterion") in verified)
            for c in envelope.get("criteria", [])):
        return "acceptance requires a complete passing envelope and independent review"
    if unchecked:
        return None
    return require_passing_check(task["attempts"][-1], check_id, task.get("envelope_receipt"))


# tasks_impl.py is_read_only_review_task and its two patterns: the Lambda bundle holds no tasks_impl.
# test_ledger_model compares the two functions.
READ_ONLY_REVIEW_TOPIC = re.compile(
    r"^(?:adversarial\s+review|re-?review|rereview|merge[- ]gate|code\s+review|pr\s+review|plan\s+review|"
    r"design\s+review|review\b|[A-Z][A-Z0-9]{1,4}-\d+\s+(?:(?:codex|claude|sonnet|opus|agy)\s+)?"
    r"(?:re-?|adversarial\s+|design\s+|plan\s+|code\s+)?review\b)", re.IGNORECASE)
READ_ONLY_REVIEW_REASON = re.compile(
    r'^(?:row:\s*)?(?:review\b|routing\s+row\s+"independent\s+review")', re.IGNORECASE)


def is_read_only_review_task(task):
    """True only for read-only review tasks, never for build, ops, or plan tasks."""
    if task.get("workspace_mode") != "repository_read":
        return False
    if task.get("task_kind") is not None:
        return task["task_kind"] == "review"
    attempts = task.get("attempts") or []
    reason = (attempts[-1].get("reason") or "").strip() if attempts else ""
    return bool(READ_ONLY_REVIEW_TOPIC.match((task.get("topic") or "").strip())
                or READ_ONLY_REVIEW_REASON.match(reason))


def save_acceptance_violation(before, after):
    """acceptance_violation for a save, which carries no arguments of the command: what tasks.py records stands in.

    The check is the attempt's latest one, the owner waiver is the owner_waiver of the history entry that this
    save adds. tasks.py accepts two more cases, so a save does too: criteria the owner deferred, when that entry
    records them as controller_verified by the latest check, which covers them; and a read-only review for
    which no check was recorded. The contract and the kind of task are also judged as they were before the save,
    so the accepting write cannot change them to get through."""
    if "envelope-v1" not in (before.get("contract"), after.get("contract")):
        return None
    noted = {}
    for entry in after["history"][len(before["history"]):]:
        if entry.get("state") == "accepted":
            noted.update(entry)
    checks = after["attempts"][-1].get("checks") or []
    latest = checks[-1] if checks else {}
    deferred, record, verified = after.get("envelope_deferred") or {}, noted.get("controller_verified") or {}, ()
    if (deferred and deferred["receipt"] == after.get("envelope_receipt") and record.get("check") == latest.get("id")
            and record.get("criteria") == deferred["criteria"]
            and set(deferred["criteria"]) <= set(latest.get("covers") or [])):
        verified = deferred["criteria"]
    return acceptance_violation(after, latest.get("id"), waived=bool(noted.get("owner_waiver")), verified=verified,
                                unchecked=not checks and is_read_only_review_task(before))


def task_violations(event_type, before, after):
    return [message for message in (
        transition_violation(event_type, before, after), attempts_violation(event_type, before, after),
        owner_violation(event_type, before, after), linear_violation(event_type, before, after))
        if message]


# ---------------------------------------------------------------------------------------------------------
# Lineage (tasks.py:1481-1574): the chain format and the spent count.

def lineage_origin_key(origin):
    key = json.dumps([origin["request_key"], origin["action_id"]], ensure_ascii=False,
                     separators=(",", ":")).encode()
    return hashlib.sha256(key).hexdigest()


def lineage_row(sequence, previous, event_item):
    """One chain line exactly as tasks.py append_lineage_index writes it; returns (line, sha256)."""
    row = {"sequence": sequence, "previous": previous, "event": event_item}
    digest = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    line = json.dumps({**row, "sha256": digest}, sort_keys=True, separators=(",", ":")) + "\n"
    return line, digest


def verify_lineage_chain(lines, origin=None):
    """Re-verify a chain the way tasks.py read_lineage_index does. Returns (entries, heads)."""
    entries, heads, previous = [], [], None
    for number, line in enumerate(lines, 1):
        row = json.loads(line)
        content = {"sequence": number, "previous": previous, "event": row["event"]}
        digest = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if type(row.get("sequence")) is not int or row != {**content, "sha256": digest}:
            raise Rejected("lineage execution chain changed")
        if origin and (row["event"].get("request_key"), row["event"].get("action_id")) != (
                origin["request_key"], origin["action_id"]):
            raise Rejected("lineage execution index contains foreign scope")
        entries.append(row["event"])
        heads.append(digest)
        previous = digest
    return entries, heads


def lineage_spent_keys(member_attempts, entries):
    """The spent set of tasks.py lineage_snapshot: member attempts plus reserve entries, as 'task:n'."""
    spent = {f"{task}:{number}" for task, numbers in member_attempts.items() for number in numbers}
    spent.update(f"{entry['task_id']}:{entry['attempt']}" for entry in entries if entry.get("kind") == "reserve")
    return sorted(spent)


# ---------------------------------------------------------------------------------------------------------
# Item keys of the single table (design 5.2)

def head_key(task_id):
    return ("T#" + task_id, "HEAD")


def event_key(task_id, seq):
    return ("T#" + task_id, f"EV#{seq:08d}")


def attempt_key(task_id, number):
    return ("T#" + task_id, f"A#{number:04d}")


def check_key(task_id, number, check_id):
    return ("T#" + task_id, f"CK#{number:04d}#{check_id}")


def pr_key(task_id, repo, number):
    return ("T#" + task_id, f"PR#{repo}#{number}")


def request_key(task_id, request_id):
    return ("T#" + task_id, "REQ#" + request_id)


def ack_key(task_id, number, message):
    return ("T#" + task_id, f"ACK#{number:04d}#{message}")


def live_key(owner, task_id):
    return ("O#" + owner, "L#" + task_id)


def done_key(month, task_id):
    return ("DONE#" + month, task_id)


def open_pr_key(repo, task_id, number):
    return ("PR#OPEN", f"{repo}#{task_id}#{number}")


def lease_key(controller):
    return ("C#" + controller, "LEASE")


def lineage_head_key(origin_key):
    return ("LIN#" + origin_key, "HEAD")


def lineage_entry_key(origin_key, sequence):
    return ("LIN#" + origin_key, f"E#{sequence:06d}")


def linear_child_key(child):
    return ("U#LINEAR", "CHILD#" + child)


def linear_parent_key(parent):
    return ("U#LINEAR", "PARENT#" + parent)


def pane_key(owner, pane):
    """Fresh-worker sentinel: panes are unique per controller socket (tasks.py:3714-3727)."""
    return ("U#PANE#" + owner.rpartition("#")[0], pane)


def worker_pk(task_id, attempt):
    return f"W#{task_id}#{attempt}"


def index_key(kind, name):
    """Enumeration index (one partition per kind): IDX#TASK, IDX#LIN and IDX#JOURNAL list what exists,
    so export and list --all reach every task, lineage and journal day by key. Written once, create-only."""
    return ("IDX#" + kind, name)


def blob_key(sha256):
    return ("BLOB#" + sha256, "META")


def record_key(name):
    return ("REC#linear", name)


def journal_pk(day):
    return "J#" + day


def feed_key(epoch_ms, unique):
    from datetime import datetime, timezone
    hour = datetime.fromtimestamp(epoch_ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H")
    return ("FEED#" + hour, f"{epoch_ms:013d}#{unique}")


# ---------------------------------------------------------------------------------------------------------
# Projection -> per-task index items (design 5.2). The planner diffs these between before and after.

def task_month(projection):
    stamp = (projection.get("last_report") or {}).get("at") or projection.get("updated_at") or ""
    return stamp[:7]


def head_attrs(projection, seq):
    attempts = projection.get("attempts") or []
    attrs = {"seq": seq, "state": projection.get("state"), "owner": projection.get("owner"),
             "attempts_n": len(attempts), "report_pending": bool(projection.get("report_pending", True)),
             "max_attempts": projection.get("max_attempts"), "topic": (projection.get("topic") or "")[:120],
             "updated_at": projection.get("updated_at")}
    if attempts and projection.get("state") in LIVE_STATES:
        attrs["live_attempt"] = len(attempts)
    if projection.get("origin"):
        attrs["origin_key"] = lineage_origin_key(projection["origin"])
    if (projection.get("linear") or {}).get("child"):
        attrs["linear_child"] = projection["linear"]["child"]
    if projection.get("envelope_sha256"):
        attrs["envelope_sha256"] = projection["envelope_sha256"]
    return attrs


def owned_index(task_id, projection, seq):
    """Items owned by one task: their writes are serialized by the HEAD seq condition."""
    items = {index_key("TASK", task_id): {"task": task_id}}
    for attempt in projection.get("attempts") or []:
        number = attempt.get("number")
        attrs = {"number": number}
        for field in ("nonce", "pane", "kind", "ended_at", "session"):
            if attempt.get(field) is not None:
                attrs[field] = attempt[field]
        items[attempt_key(task_id, number)] = attrs
        for check in attempt.get("checks") or []:
            items[check_key(task_id, number, check["id"])] = {
                "doc": canonical(check), "passed": bool(check.get("passed")),
                "sha256": check.get("sha256") or "", "file": check.get("file") or ""}
    for entry in projection.get("pr") or []:
        outcome = "merged" if "merge" in entry else ("closed" if "closed" in entry else None)
        attrs = {"url": entry["url"], "doc": canonical(entry)}
        if outcome:
            attrs["outcome"] = outcome
        items[pr_key(task_id, entry["repo"], entry["number"])] = attrs
        if outcome is None:
            items[open_pr_key(entry["repo"], task_id, entry["number"])] = {
                "task": task_id, "url": entry["url"], "deadline_at": entry.get("deadline_at") or "",
                "head": entry.get("head") or ""}
    terminal_reported = projection.get("state") in TERMINAL and not projection.get("report_pending", True)
    if not terminal_reported:
        items[live_key(projection["owner"], task_id)] = {
            "task": task_id, "state": projection.get("state"), "topic": (projection.get("topic") or "")[:120],
            "attempt": len(projection.get("attempts") or []),
            "report_pending": bool(projection.get("report_pending", True)), "seq": seq}
    else:
        items[done_key(task_month(projection), task_id)] = {
            "task": task_id, "state": projection.get("state"), "owner": projection.get("owner"),
            "topic": (projection.get("topic") or "")[:120], "seq": seq}
    if (projection.get("linear") or {}).get("child"):
        items[linear_child_key(projection["linear"]["child"])] = {"task": task_id}
    return items


def bound_panes(projection):
    """Every pane this task ever bound: attempt panes and rebind origins (tasks.py:3714-3727)."""
    panes = {attempt["pane"] for attempt in projection.get("attempts") or [] if attempt.get("pane")}
    panes.update(entry["rebind"]["from"] for entry in projection.get("history") or []
                 if isinstance(entry.get("rebind"), dict) and entry["rebind"].get("from"))
    return panes


def owners_of(projection):
    owners = {projection["owner"]}
    owners.update(entry["handoff"][key] for entry in projection.get("history") or []
                  if isinstance(entry.get("handoff"), dict) for key in ("from", "to") if entry["handoff"].get(key))
    return owners


# ---------------------------------------------------------------------------------------------------------
# Item records (unified ledger, plan section 4.2): the secretary's items as a second kind of record.
#
# A task event has no "record" key (or "task"); an item event is {"record": "item", "type": <ITEM_EVENT_TYPES>,
# "item_id", "seq", "at", "fields"}. ITEM_EVENT_TYPES is kept apart from EVENT_TYPES, so no task command, mirror
# or service operation accepts an item event or the reverse. The projection is the secretary ledger's fold
# (deskstack.ledger.fold) of the same events, key order included: item_id, kind, title, the other fields in
# ITEM_FIELD_ORDER, opened_at, updated_at, closed, then closed_at and seen_folded when they apply.
#
# Lifecycle: (absent) --item-open--> open --item-update*--> open --item-close--> closed --item-seen*--> closed.
# The reducer enforces the lifecycle and the field shapes (contracts/schemas/ledger-item.schema.json); the
# planner (ledger_core.ItemLedger) also enforces item_violations, the decision gates GT20 and GT26, on new writes.

ITEM_RECORD = "item"
ITEM_EVENT_TYPES = frozenset({"item-open", "item-update", "item-close", "item-seen"})
ITEM_ID = re.compile(r"it-[0-9]{8}-[0-9a-f]{4}")
SELF_PERSON = "p-self"
ITEM_KINDS = ("commitment", "awaiting_reply", "decision_pending", "tracking", "light_worker", "draft_pending",
              "reply_needed")
ITEM_STATES = ("todo", "doing", "waiting", "needs-user", "done", "failed")
ITEM_CLOSED_STATES = ("done", "failed")
ITEM_NEXT_ACTIONS = ("choose", "approve", "reply", "read", "none")
ITEM_CLOSE_REASONS = ("completed", "reply_received", "released", "decided", "expired", "superseded")
ITEM_SOURCE_KINDS = ("conversation", "loop", "record", "cos_ledger", "decision_log")
ITEM_CHECKLIST_STATES = ("todo", "doing", "done", "failed")
ITEM_OPTION_KEYS = ("A", "B", "C", "keep")
# The schema's property order (store.append writes ledger.jsonl lines in it, so the fold's keys follow it), then
# task_id, the item's optional link to a Chief of Staff task.
ITEM_FIELD_ORDER = ("kind", "title", "state", "counterpart", "decider", "due", "since", "next_action", "options",
                    "source", "links", "seen_at", "checklist", "close_reason", "result_link", "task_id")
ITEM_MUTABLE = ("title", "state", "counterpart", "decider", "due", "since", "next_action", "options", "source",
                "links", "seen_at", "checklist", "task_id")
ITEM_EVENT_FIELDS = {
    "item-open": frozenset(ITEM_FIELD_ORDER) - {"close_reason", "result_link"},
    "item-update": frozenset(ITEM_MUTABLE),
    "item-close": frozenset({"state", "close_reason", "result_link", "seen_at"}),
    "item-seen": frozenset(),
}
ITEM_EVENT_KEYS = ("record", "type", "item_id", "seq", "at", "fields")
PERSON = re.compile(r"p-[a-z0-9-]{1,40}")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})")
# What a host whose client config sets "items": "metadata" sends of an item (plan section 4.6, M1): these keys,
# always all of them, and nothing else. Title, counterpart, decider, options, links, checklist texts, source.ref
# and result_link stay on the host.
ITEM_MIRROR_FIELDS = ("record", "item_id", "op", "at", "kind", "state", "next_action", "due", "since", "seen_at",
                      "close_reason", "task_id", "decider_is_self", "options_count", "checklist_counts",
                      "source_kind", "links_count")


class ItemRejected(Rejected):
    """An item event breaks a rule of the item lifecycle, its field shapes or a gate (gate: "GT20", "GT26")."""

    def __init__(self, reason, gate=None):
        super().__init__(reason)
        self.gate = gate


class UnknownItem(ItemRejected):
    """No item-open event exists for the item id."""


class ClosedItem(ItemRejected):
    """The item was closed; it takes item-seen and nothing else."""


def is_item_event(event):
    return isinstance(event, dict) and event.get("record") == ITEM_RECORD


def _text(value, limit):
    return isinstance(value, str) and len(value) <= limit


def _closed_object(value, required, allowed):
    return isinstance(value, dict) and set(required) <= set(value) and set(value) <= set(allowed)


def item_field_problem(name, value):
    """None, or why value is not a valid item field (the property rules of ledger-item.schema.json)."""
    if value is None:
        return f"{name} may not be null"
    if name == "kind":
        ok = value in ITEM_KINDS
    elif name == "title":
        ok = _text(value, 120)
    elif name == "state":
        ok = value in ITEM_STATES
    elif name in ("counterpart", "decider"):
        ok = isinstance(value, str) and PERSON.fullmatch(value) is not None
    elif name in ("due", "since", "seen_at"):
        ok = isinstance(value, str) and STAMP.fullmatch(value) is not None
    elif name == "next_action":
        ok = value in ITEM_NEXT_ACTIONS
    elif name == "options":
        ok = isinstance(value, list) and 3 <= len(value) <= 4 and all(
            _closed_object(option, ("key", "label", "cost"), ("key", "label", "cost", "recommended", "why"))
            and option["key"] in ITEM_OPTION_KEYS and _text(option["label"], 120) and _text(option["cost"], 200)
            and isinstance(option.get("recommended", False), bool) and _text(option.get("why", ""), 200)
            for option in value)
    elif name == "source":
        ok = (_closed_object(value, ("kind", "ref"), ("kind", "ref")) and value["kind"] in ITEM_SOURCE_KINDS
              and _text(value["ref"], 300))
    elif name == "links":
        ok = isinstance(value, list) and len(value) <= 5 and all(_text(link, 300) for link in value)
    elif name == "checklist":
        ok = isinstance(value, list) and len(value) <= 15 and all(
            _closed_object(entry, ("text", "state"), ("text", "state")) and _text(entry["text"], 200)
            and entry["state"] in ITEM_CHECKLIST_STATES for entry in value)
    elif name == "close_reason":
        ok = value in ITEM_CLOSE_REASONS
    elif name == "result_link":
        ok = _text(value, 300)
    elif name == "task_id":
        ok = isinstance(value, str) and TASK_ID.fullmatch(value) is not None
    else:
        return f"unknown item field {name}"
    return None if ok else f"item field {name} has an invalid value"


def item_fields(fields):
    """fields in ITEM_FIELD_ORDER (the fold's key order); unknown names are refused by validate_item_event."""
    return {name: fields[name] for name in ITEM_FIELD_ORDER if name in fields}


def make_item_event(event_type, item_id, seq, *, at, fields=None):
    event = {"record": ITEM_RECORD, "type": event_type, "item_id": item_id, "seq": seq, "at": at,
             "fields": item_fields(fields or {})}
    if set(fields or {}) - set(event["fields"]):
        raise ItemRejected("unknown item fields: " + ", ".join(sorted(set(fields) - set(ITEM_FIELD_ORDER))))
    validate_item_event(event)
    return event


def validate_item_event(event):
    """The shape of one item event: its keys, type, id, seq, time, and the fields its type may carry."""
    if not isinstance(event, dict) or tuple(event) != ITEM_EVENT_KEYS or event["record"] != ITEM_RECORD:
        raise ItemRejected("an item event is {record, type, item_id, seq, at, fields} with record \"item\"")
    if event["type"] not in ITEM_EVENT_TYPES:
        raise ItemRejected(f"unknown item event type: {event['type']!r}")
    if not isinstance(event["item_id"], str) or not ITEM_ID.fullmatch(event["item_id"]):
        raise ItemRejected("invalid item ID")
    if type(event["seq"]) is not int or event["seq"] < 1:
        raise ItemRejected("item event seq must be a positive integer")
    if not isinstance(event["at"], str) or not STAMP.fullmatch(event["at"]):
        raise ItemRejected("item event at must be an RFC 3339 time with an offset")
    fields = event["fields"]
    if not isinstance(fields, dict):
        raise ItemRejected("item event fields must be an object")
    allowed = ITEM_EVENT_FIELDS[event["type"]]
    for name, value in fields.items():
        if name not in allowed:
            raise ItemRejected(f"{event['type']} may not carry {name}")
        problem = item_field_problem(name, value)
        if problem:
            raise ItemRejected(problem)
    if event["type"] == "item-open" and not {"kind", "title"} <= set(fields):
        raise ItemRejected("item-open needs kind and title")
    if event["type"] == "item-close":
        if fields.get("state") not in ITEM_CLOSED_STATES:
            raise ItemRejected(f"a closed item is done or failed, not {fields.get('state')!r}")
        if "close_reason" not in fields:
            raise ItemRejected("item-close needs a close_reason")
    if len(event_doc(event).encode("utf-8")) > EVENT_PAYLOAD_LIMIT:
        raise ItemRejected(f"item event exceeds {EVENT_PAYLOAD_LIMIT} bytes")
    return event


def apply_item(projection, event):
    """Pure reducer of one item: the projection after event ({} is the absent item)."""
    validate_item_event(event)
    kind, fields, at = event["type"], event["fields"], event["at"]
    if kind == "item-open":
        if projection:
            raise ItemRejected(f"ledger item {event['item_id']} is already open")
        result = {"item_id": event["item_id"], **fields}
        result.update(opened_at=at, updated_at=at, closed=False)
        return result
    if not projection:
        raise UnknownItem(f"no ledger item {event['item_id']}")
    if projection["item_id"] != event["item_id"]:
        raise ItemRejected("an item event belongs to another item")
    result = copy.deepcopy(projection)
    if kind == "item-seen":
        if not result["closed"]:
            raise ItemRejected(f"ledger item {event['item_id']} is not finished yet")
        result["seen_folded"] = True
        return result
    if result["closed"]:
        raise ClosedItem(f"ledger item {event['item_id']} is closed")
    for name, value in fields.items():
        result[name] = copy.deepcopy(value)
    result["updated_at"] = at
    if kind == "item-close":
        result["closed"] = True
        result["closed_at"] = at
    return result


def project_item(events):
    """The item's projection from its events (seq 1..n without gaps); {} when there are none."""
    projection = {}
    for expected, event in enumerate(sorted(events, key=lambda row: row["seq"]), 1):
        if event["seq"] != expected:
            raise ItemRejected(f"item event log has a gap at seq {expected}")
        projection = apply_item(projection, event)
    return projection


def project_items(events):
    """item_id -> projection for a log of item events of many items, in the order the items first appear."""
    by_item = {}
    for event in events:
        by_item.setdefault(event["item_id"], []).append(event)
    return {item_id: project_item(rows) for item_id, rows in by_item.items()}


def decision_option_problems(options):
    """Every rule a decision's options break (deskstack questions.validate, gate GT20); empty means valid."""
    if not isinstance(options, list):
        return ["options must be a list"]
    problems = []
    keys = [option.get("key") for option in options if isinstance(option, dict)]
    if len(keys) != len(options):
        problems.append("every option must be an object")
    choices = [key for key in keys if key in ITEM_OPTION_KEYS[:3]]
    if not 2 <= len(choices) <= 3:
        problems.append(f"needs 2-3 options besides keep, got {len(choices)}")
    if keys.count("keep") != 1:
        problems.append(f"needs exactly one keep option, got {keys.count('keep')}")
    unknown = [key for key in keys if key not in ITEM_OPTION_KEYS]
    if unknown:
        problems.append(f"unknown option keys {unknown}")
    if len(set(keys)) != len(keys):
        problems.append("option keys repeat")
    recommended = [option for option in options if isinstance(option, dict) and option.get("recommended") is True]
    if len(recommended) != 1:
        problems.append(f"needs exactly one recommended option, got {len(recommended)}")
    for option in options:
        if isinstance(option, dict) and not str(option.get("cost", "")).strip():
            problems.append(f"option {option.get('key')!r} has no cost")
        if isinstance(option, dict) and not str(option.get("label", "")).strip():
            problems.append(f"option {option.get('key')!r} has no label")
    return problems


def item_violations(event, before, after):
    """[(gate, message)] that one new item event breaks (deskstack ledger.open_item and update).

    GT20: a decision's options pass decision_option_problems and it names its decider. GT26: a decision whose
    decider is someone else is never put to the owner; the caller records it as a reply_needed item instead, and
    an update never moves the decider of a decision away from the owner. An item-open of a decision_pending item,
    and an item-update that sets options (any kind) or the decider of a decision_pending item, are checked."""
    fields = event["fields"]
    if event["type"] == "item-open":
        checked = fields.get("kind") == "decision_pending"
    elif event["type"] == "item-update":
        checked = "options" in fields or (after.get("kind") == "decision_pending" and "decider" in fields)
    else:
        checked = False
    if not checked:
        return []
    problems = decision_option_problems(after.get("options") or [])
    if problems:
        return [("GT20", "decision options rejected: " + "; ".join(problems))]
    if not after.get("decider"):
        return [("GT20", "a pending decision needs its decider")]
    if after["decider"] != SELF_PERSON:
        return [("GT26", "a decision whose decider is someone else is not put to the owner; record it as a "
                         "reply_needed item waiting on the decider")]
    return []


def item_metadata(event, projection):
    """The mirror body of one item event (plan section 4.6, M1): exactly ITEM_MIRROR_FIELDS, from the event and the
    item's projection after it. No text the owner or a counterpart wrote leaves the host."""
    options, checklist, source, links = (projection.get(name) for name in ("options", "checklist", "source", "links"))
    counts = {}
    for entry in checklist or []:
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    body = {
        "record": ITEM_RECORD, "item_id": event["item_id"], "op": event["type"], "at": event["at"],
        "kind": projection.get("kind"), "state": projection.get("state"), "next_action": projection.get("next_action"),
        "due": projection.get("due"), "since": projection.get("since"), "seen_at": projection.get("seen_at"),
        "close_reason": projection.get("close_reason"), "task_id": projection.get("task_id"),
        "decider_is_self": None if projection.get("decider") is None else projection["decider"] == SELF_PERSON,
        "options_count": len(options) if options is not None else None,
        "checklist_counts": counts if checklist is not None else None,
        "source_kind": (source or {}).get("kind"), "links_count": len(links) if links is not None else None,
    }
    return {name: body[name] for name in ITEM_MIRROR_FIELDS}


def item_head_key(item_id):
    return ("ITEM#" + item_id, "HEAD")


def item_event_key(item_id, seq):
    return ("ITEM#" + item_id, f"EV#{seq:08d}")


def item_log_key(position):
    """The ledger-wide order of item events (one partition): what <root>/items/events.jsonl holds line by line, so an
    export writes the file back in the order the events were appended."""
    return ("IDX#ITEMLOG", f"{position:012d}")


# The secretary's defaults for a new item (deskstack ledger.open_item): ItemLedger.open applies them.
ITEM_DEFAULT_STATE = {
    "commitment": "todo", "awaiting_reply": "waiting", "decision_pending": "needs-user", "tracking": "waiting",
    "light_worker": "doing", "draft_pending": "needs-user", "reply_needed": "needs-user",
}
ITEM_DEFAULT_NEXT_ACTION = {"decision_pending": "choose", "draft_pending": "approve", "reply_needed": "reply"}


# ---------------------------------------------------------------------------------------------------------
# Skills records: the main points of one attempt's skills report, written when its envelope is received.
#
# One item per attempt, SKR#<UTC month the attempt was created in>/<task>#<attempt>. The month comes from the
# attempt, so a second receive of it replaces the same item. IDX#SKR lists the months. A record names no path: the keys
# of the record, its entries and its waivers are closed, and the report's `path` and the waiver's `refused` are not
# among them.

SKILLS_RECORD_SCHEMA = "skills-record-v1"
SKILLS_RECORD_LIMIT = 16 * 1024      # canonical JSON; the largest of 228 real records was 6,132 bytes
SKILLS_PAGE_DEFAULT = 50             # about 28 RCU at the median record; the table gives 25 a second
SKILLS_PAGE_MAX = 100                # 100 records at the limit stay under Lambda's 6 MB response
SKILLS_RECORD_KEYS = frozenset({"schema", "task_id", "attempt", "attempt_created_at", "received_at", "line_sha", "host",
                                "gate", "waivers", "counts", "entries"})
SKILLS_GATES = ("pending", "passed", "waived", None)     # None: an attempt that the Skills gate does not cover
SKILLS_WAIVER_KEYS = frozenset({"at", "command", "reason"})
SKILLS_COUNT_KEYS = frozenset({"used", "skipped", "missing", "unnamed-fired", "stale"})
SKILLS_STATUSES = ("used", "skipped", "missing")         # skill_triggers.STATUSES
SKILLS_ENTRY_KEYS = frozenset({"status", "skill", "named", "event", "fired", "reason", "situation", "question", "note"})
HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
SKILLS_RECORD_SK = re.compile(r"[a-f0-9]{16}#[0-9]{4}")


def stamp_time(stamp):
    """The datetime of a text that matches STAMP; ValueError when a field is out of range.

    Before Python 3.11 datetime.fromisoformat reads no "Z" and only 3 or 6 fraction digits. Later versions pad the
    fraction or cut it to 6 digits, which is what this does for every version."""
    from datetime import datetime
    fraction = re.sub(r"\.([0-9]+)", lambda match: "." + match.group(1)[:6].ljust(6, "0"), stamp)
    return datetime.fromisoformat(fraction.replace("Z", "+00:00"))


def _epoch_ms(stamp):
    """A STAMP as epoch milliseconds, or None when the text is no such time."""
    from datetime import datetime, timedelta, timezone
    if not isinstance(stamp, str) or not STAMP.fullmatch(stamp):
        return None
    try:
        return (stamp_time(stamp) - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)
    except ValueError:
        return None


def _utc_month(stamp):
    """The YYYY-MM of a STAMP in UTC, so that one instant has one month in every offset; None when it has none."""
    from datetime import timezone
    if _epoch_ms(stamp) is None:
        return None
    try:
        utc = stamp_time(stamp).astimezone(timezone.utc)
    except OverflowError:   # the UTC time is outside the years 1 to 9999
        return None
    return f"{utc.year:04d}-{utc.month:02d}"


def skills_record_problem(record):
    """None, or why record is not a skills-record-v1. The text names the field, never its value."""
    if not isinstance(record, dict) or set(record) != SKILLS_RECORD_KEYS:
        return "a skills record is {" + ", ".join(sorted(SKILLS_RECORD_KEYS)) + "}"
    if record["schema"] != SKILLS_RECORD_SCHEMA:
        return "a skills record's schema is " + SKILLS_RECORD_SCHEMA
    if not isinstance(record["task_id"], str) or not TASK_ID.fullmatch(record["task_id"]):
        return "invalid task ID"
    if type(record["attempt"]) is not int or not 1 <= record["attempt"] <= 9999:
        return "a skills record's attempt is 1 to 9999"
    for name in ("attempt_created_at", "received_at"):
        if _epoch_ms(record[name]) is None:
            return f"a skills record's {name} is an RFC 3339 time with an offset"
    if _utc_month(record["attempt_created_at"]) is None:
        return "a skills record's attempt_created_at has no UTC month"
    line_sha = record["line_sha"]
    if line_sha is not None and not (isinstance(line_sha, str) and SHA256.fullmatch(line_sha)):
        return "a skills record's line_sha is a sha256 or null"
    if not isinstance(record["host"], str) or not HOST_NAME.fullmatch(record["host"]):
        return "a skills record's host is a host name"
    if record["gate"] not in SKILLS_GATES:
        return "a skills record's gate is pending, passed, waived or null"
    if not isinstance(record["waivers"], list) or not all(
            isinstance(waiver, dict) and set(waiver) == SKILLS_WAIVER_KEYS and _epoch_ms(waiver["at"]) is not None
            and isinstance(waiver["command"], str) and isinstance(waiver["reason"], str)
            for waiver in record["waivers"]):
        return "a skills record's waivers are {at, command, reason}"
    counts = record["counts"]
    if counts is not None and not (isinstance(counts, dict) and set(counts) == SKILLS_COUNT_KEYS and all(
            type(count) is int and count >= 0 for count in counts.values())):
        return "a skills record's counts are {" + ", ".join(sorted(SKILLS_COUNT_KEYS)) + "} or null"
    if not isinstance(record["entries"], list) or not all(
            isinstance(entry, dict) and set(entry) <= SKILLS_ENTRY_KEYS and entry.get("status") in SKILLS_STATUSES
            and all(value is None or isinstance(value, str) for value in entry.values())
            for entry in record["entries"]):
        return "a skills record's entries hold a status and texts of " + ", ".join(sorted(SKILLS_ENTRY_KEYS))
    if len(canonical(record).encode("utf-8")) > SKILLS_RECORD_LIMIT:
        return f"a skills record exceeds {SKILLS_RECORD_LIMIT} bytes"
    return None


def skills_month_pk(month):
    return "SKR#" + month


def skills_record_item(record):
    """The item that stores record, or Rejected. `ver`, the receive time, orders the receives of one attempt."""
    problem = skills_record_problem(record)
    if problem:
        raise Rejected(problem)
    scan_secrets(record, "record")
    return {"pk": skills_month_pk(_utc_month(record["attempt_created_at"])),
            "sk": f"{record['task_id']}#{record['attempt']:04d}",
            "doc": canonical(record), "ver": _epoch_ms(record["received_at"])}
