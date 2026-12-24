#!/usr/bin/env python3
"""Kernel planner and in-process ledger over an ItemStore (ledger design sections 4.1, 6 and 7).

plan(command, snapshot) is pure: it turns one command and the strongly read items it depends on into a
WriteSet, a list of conditional operations that one ItemStore.transact commits atomically (one
TransactWriteItems on DynamoDB, one BEGIN IMMEDIATE transaction on SQLite). Every item the plan depended
on appears in the WriteSet, as a write with an Eq/Absent condition or as a Check, so a commit can only
succeed if nothing the plan read has changed.

LocalLedger runs read -> plan -> transact and maps the outcome to the closed error set: a cancelled
REQ# put is a replay, a cancelled HEAD condition is Conflict, a cancelled sentinel is re-planned (and then
rejected with today's message), and busy/throttled/conflicting transactions are retried at most three
times with jitter. Nothing in setup calls this module yet; M2 wires ledger_store.py to it.

The dual-write mirror (plan_mirror, M6) assumes that the writes of one task reach it in the order the files
made them: each event applies only to the exact state its before_sha256 names. The order can still break
(an entry put back from the client's parked outbox, a wall clock that stepped back, since outbox names are
time ordered), and then only a snapshot could land out of order. So the kernel refuses, as
Conflict("mirror_stale"), a snapshot whose before or after state the task's event log already passed
through at an earlier seq: an older snapshot never rolls the service back. A mirror's malformed task is
Rejected (422), never an internal error.

save (plan_save, M9) commits the same files write where the service, not the files, is authoritative. It carries
the mirror's payload but always needs the lease, the owner as its actor, the seq it was computed from and an
allowed state transition. mirror stays as it is for dual mode.

repath (plan_repath) moves a task record from the ledger's old place to its new one, or back. It rewrites the paths
in the whole record, history included, which no other command may do.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import random
import re
import secrets
import time
from datetime import datetime, timezone

import ledger_model as model
from ledger_model import Conflict, Rejected, Unavailable, canonical
from item_store import Absent, All, Cancelled, Check, Delete, Eq, In, Lt, Present, Put, Update

REQUEST_TTL = 30 * 86400
FEED_TTL = 3 * 86400
HOOK_EVENT_TTL = 30 * 86400
FEED_WINDOW_MS = 60 * 1000
RETRIES = 3
HOOK_EVENT_LIMIT = model.HOOK_STATE_LIMIT    # one hook event line, like the HOOK state it digests
JOURNAL_TEXT_LIMIT = 16 * 1024
LEASE_HOLDER_LIMIT = 256
BLOB_LOCATION_LIMIT = 1024
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
FEED_MS = re.compile(r"[0-9]{13}")   # ASCII digits only: str.isdigit() also accepts "²", which int() refuses
JOURNAL_KEY = re.compile(r"([0-9]{13})#([A-Za-z0-9_-]{8,64})")   # writer-chosen line key: <epoch ms>#<id>
CONTROLLER_COMMANDS = frozenset(model.EVENT_TYPES - {"created", "imported", "imported-entry"} | {"new"})
WORKER_STATE_KINDS = {"CHK": model.CHECKLIST_LIMIT, "HOOK": model.HOOK_STATE_LIMIT, "DIG": model.HOOK_STATE_LIMIT}
CLAIM_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")   # a lease request_id
CLAIMS_KEPT = 32                                # replaced claims a lease remembers, to refuse their resends
FACT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
ISSUE = re.compile(r"[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*")
PR_URL = re.compile(re.escape("https://github.com/") + r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
                    r"([A-Za-z0-9._-]{1,100})/pull/([1-9][0-9]{0,9})")
MERGE_SHA = re.compile(r"[0-9a-f]{40}")
PR_CLOSE_REASONS = ("deadline", "red", "head-changed", "dirty", "draft", "owner-window", "external")


@dataclass(frozen=True)
class Command:
    type: str
    task_id: str
    request_id: str
    actor: str
    lease_epoch: int | None = None
    expected_seq: int | None = None
    payload: dict = field(default_factory=dict)

    def digest(self):
        return hashlib.sha256(canonical({"type": self.type, "task_id": self.task_id, "actor": self.actor,
                                          "payload": self.payload}).encode()).hexdigest()


@dataclass(frozen=True)
class Fact:
    """A worker fact (K2). key is chosen by the writer; seq orders last-writer-wins state."""
    task_id: str
    attempt: int
    nonce: str | None
    kind: str
    key: str = ""
    body: str = ""
    seq: int = 0


@dataclass
class WriteSet:
    ops: list
    response: dict
    noop: bool = False
    roles: dict = field(default_factory=dict)   # index in ops -> "request" | "head" | "sentinel" | "fact"


@dataclass(frozen=True)
class Committed:
    task_id: str
    seq: int
    response: dict
    replayed: bool = False


@dataclass(frozen=True)
class Posted:
    key: tuple
    existing: bool = False
    applied: bool = True


@dataclass(frozen=True)
class Leased:
    epoch: int
    replayed: bool = False


@dataclass(frozen=True)
class Context:
    at: str
    now: int
    now_ms: int
    new_id: object


class Missing(Exception):
    """The planner needs an item the snapshot did not load; LocalLedger reads it and plans again."""

    def __init__(self, keys):
        super().__init__(f"needs {len(keys)} more items")
        self.keys = list(keys)


class Snapshot:
    """Items a plan may depend on, all read strongly: the task partition plus named extra keys."""

    def __init__(self, task_items, extra=None, partitions=()):
        self.task_items = {(item["pk"], item["sk"]): item for item in task_items}
        self.extra = dict(extra or {})
        self.partitions = set(partitions)

    def get(self, key):
        if key in self.task_items:
            return self.task_items[key]
        if key in self.extra:
            return self.extra[key]
        if key[0] in self.partitions:
            return None
        raise Missing([key])

    def need(self, keys):
        missing = [key for key in keys if key not in self.task_items and key not in self.extra
                   and key[0] not in self.partitions]
        if missing:
            raise Missing(missing)
        return [self.get(key) for key in keys]

    def head(self, task_id):
        return self.task_items.get(model.head_key(task_id))

    def events(self, task_id):
        prefix = "T#" + task_id
        return [json.loads(item["doc"]) for (pk, sk), item in sorted(self.task_items.items())
                if pk == prefix and sk.startswith("EV#")]

    def projection(self, task_id):
        events = self.events(task_id)
        return model.project(events) if events else {}


def context(clock=time.time, new_id=None):
    now = clock()
    return Context(at=datetime.fromtimestamp(int(now), timezone.utc).isoformat(timespec="seconds"),
                   now=int(now), now_ms=int(now * 1000), new_id=new_id or (lambda: secrets.token_hex(16)))


# ---------------------------------------------------------------------------------------------------------
# Command builders: pure (before projection, payload) -> after projection. Messages are today's tasks.py
# ValueError texts so callers and docs keep their meaning.

def history_entry(ctx, state, note, evidence=None, **extra):
    return {"at": ctx.at, "state": state, "note": note, "evidence": list(evidence or []), **extra}


def _event(task, ctx, note, evidence=None, **extra):
    task["updated_at"] = ctx.at
    task["history"].append(history_entry(ctx, task["state"], note, evidence, **extra))


def build_new(cmd, before, snap, ctx):
    p = cmd.payload
    for name in ("topic", "cwd", "scope"):
        if not isinstance(p.get(name), str) or not p[name].strip():
            raise Rejected(f"--{name} is required")
    task = {"id": cmd.task_id, "owner": cmd.actor, "topic": p["topic"], "cwd": p["cwd"], "scope": p["scope"],
            "acceptance": list(p.get("acceptance") or []), "state": "queued",
            "max_attempts": int(p.get("max_attempts", 3)), "attempts": [], "history": [],
            "fresh_worker": bool(p.get("fresh_worker", True)), "contract": p.get("contract", "envelope-v1"),
            "created_at": ctx.at, "last_report": None, "report_pending": False, "updated_at": ctx.at}
    if p.get("slug"):
        task["slug"] = p["slug"]
    if p.get("origin"):
        task["origin"] = dict(p["origin"])
        task["lineage"] = {"members": [], "spent_attempts": 0, "history_complete": False, "index_head": None}
    task["history"].append(history_entry(ctx, "queued", "Task created"))
    return task, {}


def build_update(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    state = p.get("state")
    if state == "accepted":
        raise Rejected("acceptance uses the accepted command")
    if state not in model.TRANSITIONS.get(task["state"], set()):
        raise Rejected("invalid transition: " + str(task["state"]) + " -> " + str(state))
    if state in {"starting", "running", "reviewing", "retry"} and not p.get("evidence"):
        raise Rejected("this transition requires observed evidence")
    if task["attempts"] and task["attempts"][-1].get("ended_at") and state in {"starting", "running", "reviewing"}:
        raise Rejected("criteria ended this attempt; reserve a new attempt")
    if state == "starting" and not task["attempts"]:
        raise Rejected("reserve an attempt before resuming startup")
    if state in {"running", "reviewing"} and not (
            task["attempts"] and (task["attempts"][-1].get("pane") or task["attempts"][-1].get("session"))):
        raise Rejected("bind the observed pane before recording execution")
    if state == "needs-user":
        task["worker_settled"] = False
    task["state"] = state
    if state in model.TERMINAL or state == "needs-user":
        task["report_pending"] = True
    _event(task, ctx, p.get("note", ""), p.get("evidence"))
    return task, {}


def build_accepted(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if "accepted" not in model.TRANSITIONS.get(task["state"], set()):
        raise Rejected("invalid transition: " + str(task["state"]) + " -> accepted")
    if not p.get("evidence"):
        raise Rejected("this transition requires observed evidence")
    if task.get("contract") == "envelope-v1":
        message = model.acceptance_violation(task, p.get("check"), waived=p.get("waived_by_owner"))
        if message:
            raise Rejected(message)
    task["state"] = "accepted"
    task["report_pending"] = True
    _event(task, ctx, p.get("note", ""), p.get("evidence"))
    return task, {}


def lineage_for(snap, task):
    """The LIN# head item the command depends on, or None for a task without origin."""
    if not task.get("origin"):
        return None, None
    origin_key = model.lineage_origin_key(task["origin"])
    item, = snap.need([model.lineage_head_key(origin_key)])
    return origin_key, item


def build_attempt(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if task["state"] not in model.RESERVE_FROM:
        raise Rejected("reconcile the existing attempt before reserving another")
    origin_key, lineage = lineage_for(snap, task)
    spent = len(lineage["spent_keys"]) if lineage else len(task["attempts"])
    if spent >= task["max_attempts"]:
        raise Rejected("attempt budget exhausted over request lineage; explicit user extension required")
    number = len(task["attempts"]) + 1
    fields = {key: value for key, value in (p.get("attempt") or {}).items()
              if key not in {"number", "nonce", "pane", "created_at", "checks"}}
    attempt = {"number": number, **fields, "pane": None, "created_at": ctx.at,
               "nonce": p.get("nonce") or ctx.new_id()[:16]}
    for name in ("envelope", "worker_settled", "envelope_receipt", "envelope_sha256", "envelope_deferred"):
        task.pop(name, None)
    task["attempts"].append(attempt)
    task["state"] = "starting"
    _event(task, ctx, p.get("reason", "Attempt reserved"))
    return task, {"attempt": number, "nonce": attempt["nonce"]}


def build_bind(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if not task["attempts"]:
        raise Rejected("reserve an attempt before binding")
    attempt, pane = task["attempts"][-1], p.get("pane")
    if p.get("session"):
        if attempt.get("session") not in (None, p["session"]):
            raise Rejected("session already bound")
        attempt["session"] = p["session"]
    extra = {}
    if pane and attempt.get("pane") != pane:
        if task.get("fresh_worker") and pane == task["owner"].rpartition("#")[2]:
            raise Rejected("fresh worker cannot use the controller pane")
        if attempt.get("pane") is not None:
            if not p.get("rebind") or not p.get("evidence"):
                raise Rejected("pane already bound; use --rebind with evidence")
            extra["rebind"] = {"from": attempt["pane"], "to": pane}
        attempt["pane"] = pane
    elif p.get("rebind"):
        raise Rejected("--rebind requires a change from an already bound pane")
    _event(task, ctx, p.get("note", "Bound " + str(pane or p.get("session"))), p.get("evidence"), **extra)
    return task, {}


def envelope_item(snap, task_id, number):
    item, = snap.need([(model.worker_pk(task_id, number), "ENV")])
    return item


def build_receive(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if not task["attempts"]:
        raise Rejected("no attempt to receive from")
    number = task["attempts"][-1]["number"]
    item = envelope_item(snap, task["id"], number)
    if item is None:
        raise Rejected("no envelope has been published for the current attempt")
    if p.get("sha256") != item["sha256"]:
        raise Rejected("the envelope sha256 does not match the published envelope")
    task["envelope"] = json.loads(item["body"])
    task["envelope_sha256"] = item["sha256"]
    task["envelope_receipt"] = ctx.new_id()[:32]
    _event(task, ctx, "Received envelope " + item["sha256"][:12])
    return task, {"receipt": task["envelope_receipt"]}


def build_check(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if not task["attempts"]:
        raise Rejected("no attempt to check")
    if type(p.get("exit_status")) is not int or not model.SHA256.fullmatch(str(p.get("sha256"))):
        raise Rejected("a check needs an exit status and the output's sha256")
    check = {"id": ctx.new_id()[:12], "at": ctx.at, "file": p.get("file", ""), "sha256": p["sha256"],
             "exit_status": p["exit_status"], "passed": p["exit_status"] == 0, "note": p.get("note", ""),
             "envelope_receipt": task.get("envelope_receipt")}
    if p.get("covers"):
        check["covers"] = list(p["covers"])
    task["attempts"][-1].setdefault("checks", []).append(check)
    _event(task, ctx, "Recorded check " + check["id"])
    return task, {"check": check["id"]}


def build_reported(cmd, before, snap, ctx):
    task = json.loads(json.dumps(before))
    task["last_report"] = {"at": ctx.at, "note": cmd.payload.get("note", "")}
    task["report_pending"] = False
    _event(task, ctx, "Reported to user: " + cmd.payload.get("note", ""))
    return task, {}


def build_pr(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    match = PR_URL.fullmatch(p.get("url") or "")
    if not match or match.group(2) in {".", ".."}:
        raise Rejected("--url must be https://github.com/<owner>/<repo>/pull/<number>")
    prs = task.setdefault("pr", [])
    if any(entry["url"] == p["url"] for entry in prs):
        return before, {"added": False}
    prs.append({"url": p["url"], "repo": match.group(1) + "/" + match.group(2), "number": int(match.group(3)),
                "added_at": ctx.at, **(p.get("gate") or {})})
    _event(task, ctx, "Pull request recorded: " + p["url"])
    return task, {"added": True}


def build_pr_closed(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if p.get("reason") not in PR_CLOSE_REASONS:
        raise Rejected("--reason must be one of " + ", ".join(PR_CLOSE_REASONS))
    if not MERGE_SHA.fullmatch(p.get("head") or ""):
        raise Rejected("--head must be a 40-hex commit")
    entry = next((e for e in task.get("pr", []) if e["url"] == p.get("url")), None)
    if entry is None:
        raise Rejected("record the pull request with `pr` before `pr-closed`")
    if "merge" in entry:
        raise Rejected("a merge is already recorded for " + p["url"])
    if "closed" in entry:
        if (entry["closed"].get("reason"), entry["closed"].get("head")) == (p["reason"], p["head"]):
            return before, {"added": False}
        raise Rejected("a different close is already recorded for " + p["url"])
    closed = {"reason": p["reason"], "head": p["head"], "at": p.get("at") or ctx.at}
    entry["closed"] = dict(closed, recorded_at=ctx.at)
    _event(task, ctx, "Pull request closed by the PR window gate (" + p["reason"] + "), branch kept: " + p["url"],
           pr_closed=dict(closed, url=p["url"]))
    return task, {"added": True}


def build_merged(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    if not MERGE_SHA.fullmatch(p.get("sha") or ""):
        raise Rejected("--sha must be the 40-hex merge commit")
    entry = next((e for e in task.get("pr", []) if e["url"] == p.get("url")), None)
    if entry is None:
        raise Rejected("record the pull request with `pr` before `merged`")
    if "closed" in entry:
        raise Rejected("the pull request is recorded closed by the PR window gate: " + p["url"])
    merge = {"sha": p["sha"], "by": p.get("by", "controller"), "deleted_branch": bool(p.get("deleted_branch"))}
    if "merge" in entry:
        if {key: entry["merge"].get(key) for key in merge} == merge:
            return before, {"added": False}
        raise Rejected("a different merge is already recorded for " + p["url"])
    entry["merge"] = dict(merge, recorded_at=ctx.at)
    _event(task, ctx, ("Owner" if merge["by"] == "owner" else "Controller") + " merge recorded: " + p["url"],
           merge=dict(merge, url=p["url"]))
    return task, {"added": True}


def build_handoff(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    target = p.get("to")
    if not isinstance(target, str) or not target or target == task["owner"]:
        raise Rejected("handoff needs a different target controller")
    _target_lease_check(snap, target)
    _event(task, ctx, p.get("note", "Handoff to " + target), p.get("evidence"),
           handoff={"from": task["owner"], "to": target})
    task["owner"] = target
    return task, {"to": target}


def issue_identifier(value):
    if not isinstance(value, str) or not ISSUE.fullmatch(value):
        raise Rejected("Linear identifier must be a team key and positive issue number (ABC-173)")
    return value.upper()


def build_linear_attach(cmd, before, snap, ctx):
    p, task = cmd.payload, json.loads(json.dumps(before))
    child, parent = issue_identifier(p.get("child")), issue_identifier(p.get("parent"))
    if child == parent:
        raise Rejected("Linear child must differ from parent")
    if task.get("linear"):
        raise Rejected("Linear identifiers are already attached")
    owner_of_child, parent_as_child, child_as_parent = snap.need(
        [model.linear_child_key(child), model.linear_child_key(parent), model.linear_parent_key(child)])
    if owner_of_child is not None:
        raise Rejected("Linear child already belongs to a task")
    if parent_as_child is not None or child_as_parent is not None:
        raise Rejected("Linear parent and child roles must not overlap")
    snap.need([model.linear_parent_key(parent)])
    task["linear"] = {"child": child, "parent": parent, "state": None, "history": []}
    _event(task, ctx, "Linear attached: " + p.get("note", ""))
    return task, {}


def build_generic(cmd, before, snap, ctx):
    """Any other event type: tasks.py computes the change (D0 7.2) and the kernel checks it."""
    p = cmd.payload
    allowed = model.COMMAND_FIELDS.get(cmd.type) or frozenset()
    for op in p.get("changes") or []:
        field = (op.get("path") or [None])[0] if isinstance(op, dict) else None
        if field == "history":
            raise Rejected("history is append-only")
        if field not in allowed | model.ALWAYS_FIELDS:
            raise Rejected(f"{cmd.type} may not change {field}")
    task = model.apply_changes(before, p.get("changes") or [])
    task["updated_at"] = ctx.at
    task["history"] = before["history"] + list(p.get("history") or [])
    return task, {}


BUILDERS = {
    "new": build_new, "update": build_update, "accepted": build_accepted, "attempt": build_attempt,
    "bind": build_bind, "worker-open": build_bind, "receive": build_receive, "check": build_check,
    "reported": build_reported, "pr": build_pr, "pr-closed": build_pr_closed, "merged": build_merged,
    "handoff": build_handoff, "linear-attach": build_linear_attach,
}


# ---------------------------------------------------------------------------------------------------------
# The planner

def _lease_check(snap, controller, epoch):
    key = model.lease_key(controller)
    lease, = snap.need([key])
    if lease is None or epoch is None or lease.get("epoch") != epoch:
        raise Conflict(lease.get("epoch") if lease else None, "lease_superseded")
    return Check(key, Eq("epoch", epoch))


def _target_lease_check(snap, target):
    """The condition (design 6.2, handoff row) that the new owner of a task holds the lease the plan saw."""
    key = model.lease_key(target)
    lease, = snap.need([key])
    if lease is None:
        raise Rejected("the target controller holds no lease")
    return Check(key, Eq("epoch", lease["epoch"]))


def _head_condition(cmd, head, event_type, before, after):
    conds = [Eq("seq", head["seq"]), Eq("owner", cmd.actor)]
    if before["state"] != after["state"]:
        allowed = sorted(state for state, targets in model.STATE_RULES.get(event_type, {}).items()
                         if after["state"] in targets)
        conds.append(In("state", tuple(allowed)))
    if event_type == "attempt":
        conds.append(Eq("attempts_n", len(before["attempts"])))
    return All(tuple(conds))


def _index_ops(task_id, before, after, seq, add, new_seq=None):
    old = model.owned_index(task_id, before, seq) if before else {}
    new = model.owned_index(task_id, after, seq + 1 if new_seq is None else new_seq)
    for key, attrs in new.items():
        item = {"pk": key[0], "sk": key[1], **attrs}
        if key not in old:
            add("sentinel" if key[0] in {"U#LINEAR", "PR#OPEN"} or key[0].startswith("O#") else "owned",
                Put(item, Absent()))
        elif old[key] != attrs:
            if key[1].startswith("PR#") and "outcome" in attrs and "outcome" not in old[key]:
                add("sentinel", Update(key, attrs, (), Absent("outcome")))
            else:
                add("owned", Put(item))
    for key in old:
        if key not in new:
            add("sentinel", Delete(key, Present()))


def _pane_ops(cmd, snap, before, after, add):
    """Fresh-worker panes are unique per controller socket, forever; handoff carries them to the new socket."""
    previous = {a["number"]: a.get("pane") for a in before.get("attempts") or []}
    changed = [a for a in after.get("attempts") or [] if a.get("pane") and previous.get(a["number"]) != a["pane"]]
    for attempt in changed:
        key = model.pane_key(after["owner"], attempt["pane"])
        existing, = snap.need([key])
        if after.get("fresh_worker") and (existing is not None or attempt["pane"] in model.bound_panes(before)):
            raise Rejected("fresh worker cannot use a previously bound pane")
        if existing is None:
            add("sentinel", Put({"pk": key[0], "sk": key[1], "task": cmd.task_id, "attempt": attempt["number"]},
                                Absent()))
    if before.get("owner") != after.get("owner"):
        for pane in sorted(model.bound_panes(after)):
            key = model.pane_key(after["owner"], pane)
            if model.pane_key(before["owner"], pane) == key:
                continue
            existing, = snap.need([key])
            if existing is None:
                add("sentinel", Put({"pk": key[0], "sk": key[1], "task": cmd.task_id, "attempt": 0}, Absent()))


def _linear_ops(cmd, snap, before, after, add):
    old, new = before.get("linear") or {}, after.get("linear") or {}
    if not new or old.get("child") == new.get("child"):
        return
    child, parent = new["child"], new["parent"]
    owner_of_child, parent_as_child, child_as_parent = snap.need(
        [model.linear_child_key(child), model.linear_child_key(parent), model.linear_parent_key(child)])
    if owner_of_child is not None and owner_of_child.get("task") != cmd.task_id:
        raise Rejected("Linear child already belongs to a task")
    if parent_as_child is not None or child_as_parent is not None:
        raise Rejected("Linear parent and child roles must not overlap")
    for key in (model.linear_child_key(parent), model.linear_parent_key(child)):
        add("sentinel", Check(key, Absent()))
    key = model.linear_parent_key(parent)
    record, = snap.need([key])
    if record is None:
        add("sentinel", Put({"pk": key[0], "sk": key[1], "tasks": [cmd.task_id], "ver": 1}, Absent()))
    else:
        add("sentinel", Update(key, {"tasks": sorted(set(record["tasks"]) | {cmd.task_id}), "ver": record["ver"] + 1},
                          (), Eq("ver", record["ver"])))


def _lineage_ops(cmd, snap, before, after, add):
    """New members and reservations append to the LIN# chain under the head's version (tasks.py 1541-1621)."""
    if not after.get("origin"):
        return
    added = after["attempts"][len(before.get("attempts") or []):]
    if before and not added:
        return
    origin_key, head = lineage_for(snap, after)
    origin = after["origin"]
    if not before:
        entry = {"kind": "member", "task_id": cmd.task_id, "origin_receipt_sha256": origin.get("receipt_sha256")}
    else:
        entry = {"kind": "reserve", "task_id": cmd.task_id, "attempt": added[0]["number"], "nonce": added[0]["nonce"]}
    entry = {**entry, "request_key": origin["request_key"], "action_id": origin["action_id"]}
    sequence = (head["entries"] if head else 0) + 1
    line, digest = model.lineage_row(sequence, head["chain_head"] if head else None, entry)
    spent = set(head["spent_keys"] if head else [])
    members = set(head["members"] if head else [])
    if entry["kind"] == "reserve":
        spent.add(f"{cmd.task_id}:{entry['attempt']}")
    members.add(cmd.task_id)
    attrs = {"origin_key": origin_key, "spent_keys": sorted(spent), "members": sorted(members),
             "chain_head": digest, "entries": sequence, "ver": (head["ver"] if head else 0) + 1}
    key = model.lineage_head_key(origin_key)
    if head is None:
        add("sentinel", Put({"pk": key[0], "sk": key[1], **attrs}, Absent()))
        index = model.index_key("LIN", origin_key)
        add("sentinel", Put({"pk": index[0], "sk": index[1], "origin_key": origin_key}, Absent()))
    else:
        add("sentinel", Update(key, attrs, (), Eq("ver", head["ver"])))
    entry_key = model.lineage_entry_key(origin_key, sequence)
    add("sentinel", Put({"pk": entry_key[0], "sk": entry_key[1], "line": line, "sha256": digest}, Absent()))
    after["lineage"] = {**(after.get("lineage") or {}), "index_head": digest}


def plan(cmd, snap, ctx):
    """Pure: one controller command plus its snapshot -> WriteSet. Raises Conflict, Rejected or Missing."""
    if cmd.type not in CONTROLLER_COMMANDS:
        raise Rejected(f"unknown command: {cmd.type!r}")
    if not model.TASK_ID.fullmatch(cmd.task_id or ""):
        raise Rejected("invalid task ID")
    if not cmd.request_id:
        raise Rejected("a command needs a request_id")
    model.scan_secrets(cmd.payload)
    if cmd.type == "save" and (cmd.lease_epoch is None or cmd.expected_seq is None):
        raise Rejected("a save needs lease_epoch and expected_seq")
    request = snap.get(model.request_key(cmd.task_id, cmd.request_id))
    if request is not None:
        if request["digest"] != cmd.digest():
            raise Rejected("request_id was already used for a different command")
        return WriteSet([], json.loads(request["doc"]), noop=True)
    if cmd.type == "mirror":
        return plan_mirror(cmd, snap, ctx)
    if cmd.type == "save":
        return plan_save(cmd, snap, ctx)
    if cmd.type == "repath":
        return plan_repath(cmd, snap, ctx)
    head = snap.head(cmd.task_id)
    event_type = "created" if cmd.type == "new" else cmd.type
    if cmd.type == "new":
        if head is not None:
            raise Rejected("task already exists")
        before, seq = {}, 0
    else:
        if head is None:
            raise Rejected("unknown task")
        if head["owner"] != cmd.actor:
            raise Rejected("mutation requires this task's verified controller owner")
        if cmd.expected_seq is not None and cmd.expected_seq != head["seq"]:
            raise Conflict(head["seq"])
        before, seq = snap.projection(cmd.task_id), head["seq"]
    lease = _lease_check(snap, cmd.actor, cmd.lease_epoch)
    after, extra = BUILDERS.get(cmd.type, build_generic)(cmd, before, snap, ctx)
    if after is before:
        return WriteSet([], {"task_id": cmd.task_id, "seq": seq, "type": event_type, **extra}, noop=True)
    after = json.loads(json.dumps(after))
    lineage_ops = []
    _lineage_ops(cmd, snap, before, after, lambda role, op: lineage_ops.append((role, op)))
    violations = model.task_violations(event_type, before, after)
    if violations:
        raise Rejected(violations[0])
    if event_type == "accepted" and after.get("contract") == "envelope-v1" and not cmd.payload.get("waived_by_owner"):
        message = model.require_passing_check(after["attempts"][-1], cmd.payload.get("check"),
                                              after.get("envelope_receipt"))
        if message:
            raise Rejected(message)
    changes, history = model.task_changes(before, after)
    event = model.make_event(event_type, cmd.task_id, seq + 1, request_id=cmd.request_id, actor=cmd.actor,
                             at=ctx.at, changes=changes, history=history)
    if model.apply(before, event) != after:
        raise Rejected("event does not reproduce the planned projection")
    response = {"task_id": cmd.task_id, "seq": seq + 1, "type": event_type, **extra}
    ops, roles = [], {}

    def add(role, op):
        roles[len(ops)] = role
        ops.append(op)

    attrs = model.head_attrs(after, seq + 1)
    if head is None:
        add("head", Put({"pk": "T#" + cmd.task_id, "sk": "HEAD", **attrs}, Absent()))
    else:
        removed = tuple(sorted(set(head) - set(attrs) - {"pk", "sk"}))
        add("head", Update(model.head_key(cmd.task_id), attrs, removed,
                           _head_condition(cmd, head, event_type, before, after)))
    add("head", Put({"pk": "T#" + cmd.task_id, "sk": model.event_key(cmd.task_id, seq + 1)[1],
                     "doc": model.event_doc(event)}, Absent()))
    add("request", Put({"pk": "T#" + cmd.task_id, "sk": "REQ#" + cmd.request_id, "doc": canonical(response),
                        "digest": cmd.digest(), "ttl": ctx.now + REQUEST_TTL}, Absent()))
    add("lease", lease)
    for role, op in lineage_ops:
        add(role, op)
    _index_ops(cmd.task_id, before, after, seq, add)
    _pane_ops(cmd, snap, before, after, add)
    _linear_ops(cmd, snap, before, after, add)
    if event_type == "handoff":
        add("lease", _target_lease_check(snap, after["owner"]))
    if event_type == "receive":
        key = (model.worker_pk(cmd.task_id, after["attempts"][-1]["number"]), "ENV")
        add("sentinel", Check(key, Eq("sha256", after["envelope_sha256"])))
    feed = model.feed_key(ctx.now_ms, ctx.new_id())
    add("feed", Put({"pk": feed[0], "sk": feed[1], "kind": event_type, "task": cmd.task_id,
                     "attempt": len(after.get("attempts") or []), "owner": after["owner"], "seq": seq + 1,
                     "ttl": ctx.now + FEED_TTL}, Absent()))
    return WriteSet(ops, response, roles=roles)


MIRROR_SNAPSHOT_LIMIT = 192 * 1024   # a snapshot travels in one request (lambda_handler.REQUEST_LIMIT, 256 KiB)
MIRROR_SOURCE = re.compile(r"[a-z][a-z0-9-]{0,63}")   # the tasks.py command name


def _mirror_events(cmd, task, at, source):
    """The events that create, from the files' snapshot, a task the service does not hold: seq 1 `imported`
    with every field (history emptied) and the appends that complete it, as ledger_import.task_events
    (model.snapshot_changes), then the history in `imported-entry` chunks that each stay under the event payload
    cap. refs name the command (mirror or save)."""
    changes, parts = model.snapshot_changes(task)
    refs = [{cmd.type: "snapshot", "source": source}]
    events = [model.make_event("imported", cmd.task_id, 1, request_id=cmd.request_id, actor=cmd.actor, at=at,
                               changes=changes, refs=refs)]
    for part in parts:
        events.append(model.make_event("imported-entry", cmd.task_id, len(events) + 1, request_id=cmd.request_id,
                                       actor=cmd.actor, at=at, changes=part, refs=refs))
    chunk = []
    for entry in task.get("history") or []:
        if chunk and len(model.event_doc({"history": chunk + [entry]}).encode("utf-8")) > model.EVENT_PAYLOAD_LIMIT - 4096:
            events.append(model.make_event("imported-entry", cmd.task_id, len(events) + 1, request_id=cmd.request_id,
                                           actor=cmd.actor, at=at, history=chunk, refs=refs))
            chunk = []
        chunk.append(entry)
    if chunk:
        events.append(model.make_event("imported-entry", cmd.task_id, len(events) + 1, request_id=cmd.request_id,
                                       actor=cmd.actor, at=at, history=chunk, refs=refs))
    return events


def plan_mirror(cmd, snap, ctx):
    """The dual write of design 13 M6: apply one files write, as the client computed it, to the service.

    Files are authoritative in dual mode, so the kernel neither re-plans the command nor checks the state
    machine: it applies the client's change verbatim and keeps HEAD, the owned indices, the pane and Linear
    sentinels, REQ# and the feed in step. It needs no lease. What still binds it:
    - authority: the control function lets a controller session submit only as an actor it owns
      (lambda_handler._own); here the task's current owner and its owner after the change must belong to
      the actor's session too (model.controller_session), so a mirror never touches, or hands a task to,
      another session's controller;
    - concurrency: HEAD is written under Eq(seq) and Eq(owner) (Absent for a new task), every event, REQ#
      and the feed item under Absent, and cmd.expected_seq is honoured as for other commands;
    - content: plan() has scanned the payload for secrets; each event stays under EVENT_PAYLOAD_LIMIT, a
      snapshot under MIRROR_SNAPSHOT_LIMIT, and the result must equal the files' task (after_sha256).
    Payload: source (the tasks.py command), before_sha256 / after_sha256 (model.task_digest of the task
    before and after the files write; before is null for a new task), and either
      event: {"at", "changes", "history"} from model.mirror_changes(before, after), or
      snapshot: the whole task after the write, for a task the service lacks or holds in another state.
    An event for a task the service lacks is Rejected("unknown task"); an event whose before is not the
    service's task is Conflict("mirror_diverged"). The client then resends the snapshot.

    Ordering: the files' states of one task form a chain, and the client sends the writes of one task in the
    order it made them (ledger_client's outbox order). A snapshot can still arrive late: a parked entry put
    back into the outbox, or a wall clock that stepped back between two writes. So a snapshot for a task the
    service holds is refused with Conflict("mirror_stale") when its after_sha256 or before_sha256 names a state
    the service held at an earlier seq than its current one: the service has already moved past that write,
    and applying it would roll the task back. The event path needs no such check, since it applies only to
    the exact state named by before_sha256.
    Shapes: the result must keep the task's id and have the field shapes the indices are derived from
    (model.mirror_task_violation); anything else is Rejected (422), never an internal error."""
    return _fitting(_plan_mirror, cmd, snap, ctx)


def plan_save(cmd, snap, ctx):
    """One files write committed by a service that is authoritative for the task record (M9 plan 4.1).

    The payload is the mirror's, and so are its caps, shapes, key order and "the result is the files' task"
    check. Unlike a mirror, a save always checks, in the planner and again as conditions of the transaction:
    - concurrency: cmd.expected_seq is the task's seq, 0 for a task the service lacks; else Conflict with
      the current seq (0 when the service lacks the task). before_sha256 must name the state at that seq
      (Conflict "save_diverged"): the change was computed from it;
    - ownership: the actor is the task's owner (of a new task: becomes it) and holds the lease at
      cmd.lease_epoch; else Rejected, or Conflict "lease_superseded". The owner after the change stays in the
      actor's session, as for a mirror, and a new owner holds a lease, as for a handoff;
    - the rules of the commands for state, attempts and acceptance: model.save_violation.
    Like a mirror, a save writes the task record only: the lineage chain stays with the files.
    A save that would change nothing commits nothing ("applied": false). A resend with the same request_id
    gets the stored response from REQ# (plan), also after the lease or the seq moved on."""
    return _fitting(_plan_save, cmd, snap, ctx)


def plan_repath(cmd, snap, ctx):
    """The ledger's move applied to one task record: every path below the old place names the new one, or back.

    This is the one command that rewrites history, so it carries no text to write. The payload names the home, the
    direction, the occurrences to skip and the digests of the task before and after (model.repath_problem), and the
    kernel computes the result from its own two constants (model.repath_task). What binds it:
    - authority: as for a mirror, the actor and the task's owner belong to the same session, and no lease is needed.
      Unlike a mirror, a repath never changes the owner, and it never changes the origin. When one of them holds the
      old place, skip leaves it: other items are keyed by it (leases and panes, the lineage) and would stay behind;
    - concurrency: before_sha256 must name the service's task, else Conflict "repath_diverged"; expected_seq is
      honoured, and HEAD is written under Eq(seq);
    - content: the result must be the task named by after_sha256, else Rejected.
    A task that already is the one named by after_sha256 is answered without a write ("applied": false). A caller can
    therefore send a repath from a task to itself to learn whether the service knows the command.
    An older snapshot that arrives later is "mirror_stale": the event log holds the state before the repath."""
    return _fitting(_plan_repath, cmd, snap, ctx)


def _fitting(planner, cmd, snap, ctx):
    try:
        return planner(cmd, snap, ctx)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        # mirror_task_violation covers the shapes tasks.py writes; a payload it does not foresee still ends as
        # a refusal of this one request, not as an internal error that the client would resend for ever.
        raise Rejected(f"the mirrored task does not fit the service ({type(error).__name__})") from None


def _files_write(cmd):
    """(after_sha256, before_sha256, source) of a mirror or save payload."""
    p = cmd.payload
    after_sha, before_sha, source = p.get("after_sha256"), p.get("before_sha256"), p.get("source")
    if not isinstance(after_sha, str) or not model.SHA256.fullmatch(after_sha):
        raise Rejected(f"a {cmd.type} needs after_sha256")
    if before_sha is not None and not (isinstance(before_sha, str) and model.SHA256.fullmatch(before_sha)):
        raise Rejected("before_sha256 is a sha256 or null")
    if not isinstance(source, str) or not MIRROR_SOURCE.fullmatch(source):
        raise Rejected(f"a {cmd.type} names its tasks.py command in source")
    return after_sha, before_sha, source


def _check_snapshot(cmd, snapshot, after_sha):
    if len(canonical(snapshot).encode("utf-8")) > MIRROR_SNAPSHOT_LIMIT:
        raise Rejected(f"a {cmd.type} snapshot exceeds {MIRROR_SNAPSHOT_LIMIT} bytes")
    if snapshot.get("id") != cmd.task_id or model.task_digest(snapshot) != after_sha:
        raise Rejected(f"the {cmd.type} snapshot is not the task named by after_sha256")


def _event_write(cmd, ctx, event, seq, source):
    """The event of a files write that carries its change."""
    changes, history = event.get("changes", []), event.get("history", [])
    if not isinstance(changes, list) or not isinstance(history, list):
        raise Rejected(f"a {cmd.type} event carries changes and history lists")
    return [model.make_event(cmd.type, cmd.task_id, seq + 1, request_id=cmd.request_id, actor=cmd.actor,
                             at=ctx.at, changes=changes, history=history, refs=[{"source": source}])]


def _snapshot_write(cmd, ctx, snapshot, current, seq, source):
    """The events of a files write that carries the whole task: a new one, or the change from current."""
    if not current:
        return _mirror_events(cmd, snapshot, snapshot.get("created_at") or ctx.at, source)
    changes, history = model.mirror_changes(current, snapshot)
    return [model.make_event(cmd.type, cmd.task_id, seq + 1, request_id=cmd.request_id, actor=cmd.actor,
                             at=ctx.at, changes=changes, history=history,
                             refs=[{cmd.type: "resync", "source": source}])]


def _written_task(cmd, current, events, after_sha):
    """The task after events, checked: it is the files' task, keeps its id, has the shapes the indices need and
    stays with the actor's session."""
    session, after = model.controller_session(cmd.actor), current
    for item in events:
        after = model.apply(after, item)
    if model.task_digest(after) != after_sha:
        raise Rejected(f"the {cmd.type} does not reproduce the files")
    if after.get("id") != cmd.task_id:
        raise Rejected(f"a {cmd.type} may not change the task's id")
    problem = model.mirror_task_violation(after)
    if problem:
        raise Rejected(problem)
    if model.controller_session(after.get("owner") or "") != session:
        raise Rejected(f"a {cmd.type} may not hand a task to another session's controller")
    return after


def _plan_save(cmd, snap, ctx):
    after_sha, before_sha, source = _files_write(cmd)
    head = snap.head(cmd.task_id)
    if head is not None and head["owner"] != cmd.actor:
        raise Rejected("mutation requires this task's verified controller owner")
    seq = head["seq"] if head is not None else 0
    if cmd.expected_seq != seq:
        raise Conflict(seq)
    lease = _lease_check(snap, cmd.actor, cmd.lease_epoch)
    current = snap.projection(cmd.task_id) if head is not None else {}
    current_sha = model.task_digest(current) if current else None
    response = {"task_id": cmd.task_id, "seq": seq, "type": "save", "applied": False}
    if current_sha == after_sha:
        return WriteSet([], response, noop=True)
    if before_sha != current_sha:
        raise Conflict(seq, "save_diverged")
    snapshot, event = cmd.payload.get("snapshot"), cmd.payload.get("event")
    if isinstance(snapshot, dict):
        _check_snapshot(cmd, snapshot, after_sha)
        events = _snapshot_write(cmd, ctx, snapshot, current, seq, source)
    elif isinstance(event, dict) and current:
        events = _event_write(cmd, ctx, event, seq, source)
    else:
        raise Rejected("a save carries the event of a stored task's change, or a snapshot")
    after = _written_task(cmd, current, events, after_sha)
    if head is None and after["owner"] != cmd.actor:
        raise Rejected("mutation requires this task's verified controller owner")
    problem = model.save_violation(current, after)
    if problem:
        raise Rejected(problem)
    leases = [lease]
    if after["owner"] != cmd.actor:
        leases.append(_target_lease_check(snap, after["owner"]))
    new_seq = events[-1]["seq"]
    response = {**response, "seq": new_seq, "applied": True}
    writeset = _mirror_writes(cmd, snap, ctx, head, current, after, events, seq, new_seq, response)
    for check in leases:
        writeset.roles[len(writeset.ops)] = "lease"
        writeset.ops.append(check)
    return writeset


def _plan_mirror(cmd, snap, ctx):
    p = cmd.payload
    after_sha, before_sha, source = _files_write(cmd)
    session = model.controller_session(cmd.actor)
    head = snap.head(cmd.task_id)
    if head is not None:
        if model.controller_session(head["owner"]) != session:
            raise Rejected("mutation requires this task's verified controller owner")
        if cmd.expected_seq is not None and cmd.expected_seq != head["seq"]:
            raise Conflict(head["seq"])
    current = snap.projection(cmd.task_id) if head is not None else {}
    seq = head["seq"] if head is not None else 0
    response = {"task_id": cmd.task_id, "seq": seq, "type": "mirror", "applied": False}
    if head is not None and model.task_digest(current) == after_sha:
        return WriteSet([], response, noop=True)   # the service already holds this files state
    snapshot, event = p.get("snapshot"), p.get("event")
    if isinstance(snapshot, dict):
        _check_snapshot(cmd, snapshot, after_sha)
        if head is not None:
            held, now_sha = _states_held(snap.events(cmd.task_id)), model.task_digest(current)
            for digest in (after_sha, before_sha):
                if digest is not None and digest != now_sha and digest in held:
                    raise Conflict(seq, "mirror_stale")
        events = _snapshot_write(cmd, ctx, snapshot, current, seq, source)
    elif isinstance(event, dict):
        if head is None:
            raise Rejected("unknown task")
        if model.task_digest(current) != before_sha:
            raise Conflict(seq, "mirror_diverged")
        events = _event_write(cmd, ctx, event, seq, source)
    else:
        raise Rejected("a mirror carries an event or a snapshot")
    after = _written_task(cmd, current, events, after_sha)
    new_seq = events[-1]["seq"]
    response = {**response, "seq": new_seq, "applied": True}
    return _mirror_writes(cmd, snap, ctx, head, current, after, events, seq, new_seq, response)


def _plan_repath(cmd, snap, ctx):
    change, head = cmd.payload, snap.head(cmd.task_id)
    problem = model.repath_problem(change)
    if problem:
        raise Rejected(problem)
    if head is None:
        raise Rejected("unknown task")
    if model.controller_session(head["owner"]) != model.controller_session(cmd.actor):
        raise Rejected("mutation requires this task's verified controller owner")
    seq = head["seq"]
    if cmd.expected_seq is not None and cmd.expected_seq != seq:
        raise Conflict(seq)
    current = snap.projection(cmd.task_id)
    current_sha = model.task_digest(current)
    response = {"task_id": cmd.task_id, "seq": seq, "type": "repath", "applied": False}
    if current_sha == change["after_sha256"]:
        return WriteSet([], response, noop=True)
    if current_sha != change["before_sha256"]:
        raise Conflict(seq, "repath_diverged")
    event = model.make_event("repath", cmd.task_id, seq + 1, request_id=cmd.request_id, actor=cmd.actor, at=ctx.at,
                             repath=change)
    after = _written_task(cmd, current, [event], change["after_sha256"])
    for name in ("owner", "origin"):
        if current.get(name) != after.get(name):
            raise Rejected(f"a repath may not change the task's {name}")
    response = {**response, "seq": seq + 1, "applied": True}
    return _mirror_writes(cmd, snap, ctx, head, current, after, [event], seq, seq + 1, response)


def _states_held(events):
    """{digest: seq} of every state the task's event log passed through before its current (last) one."""
    projection, held = {}, {}
    for event in sorted(events, key=lambda row: row["seq"])[:-1]:
        projection = model.apply(projection, event)
        held[model.task_digest(projection)] = event["seq"]
    return held


def _mirror_writes(cmd, snap, ctx, head, current, after, events, seq, new_seq, response):
    """The WriteSet of a checked mirror, save or repath: HEAD, events, REQ#, owned indices, sentinels and the feed."""
    ops, roles = [], {}

    def add(role, op):
        roles[len(ops)] = role
        ops.append(op)

    attrs = model.head_attrs(after, new_seq)
    if head is None:
        add("head", Put({"pk": "T#" + cmd.task_id, "sk": "HEAD", **attrs}, Absent()))
    else:
        removed = tuple(sorted(set(head) - set(attrs) - {"pk", "sk"}))
        add("head", Update(model.head_key(cmd.task_id), attrs, removed,
                           All((Eq("seq", seq), Eq("owner", head["owner"])))))
    for item in events:
        add("head", Put({"pk": "T#" + cmd.task_id, "sk": model.event_key(cmd.task_id, item["seq"])[1],
                         "doc": model.event_doc(item)}, Absent()))
    request_item = {"pk": "T#" + cmd.task_id, "sk": "REQ#" + cmd.request_id, "doc": canonical(response),
                    "digest": cmd.digest(), "ttl": ctx.now + REQUEST_TTL}
    add("request", Put(request_item, Absent()))
    _index_ops(cmd.task_id, current, after, seq, add, new_seq=new_seq)
    # A task new to the service takes the pane sentinels of its attempts under its owner (a rebind origin or
    # a former owner's pane, which ledger_import also records, stays for the import to add).
    _pane_ops(cmd, snap, current or {"owner": after.get("owner")}, after, add)
    _linear_ops(cmd, snap, current, after, add)
    feed = model.feed_key(ctx.now_ms, ctx.new_id())
    add("feed", Put({"pk": feed[0], "sk": feed[1], "kind": cmd.type, "task": cmd.task_id,
                     "attempt": len(after.get("attempts") or []), "owner": after.get("owner"), "seq": new_seq,
                     "ttl": ctx.now + FEED_TTL}, Absent()))
    return WriteSet(ops, response, roles=roles)


def plan_lease(controller, holder, snap, ctx, expected_epoch=None, claim=None):
    """Take the lease at the next epoch. claim names this request, so that a resend after a lost answer finds it:
    while it holds the lease the resend is a replay at the same epoch. Once another holder replaced it, with a
    claim or without one, the resend is Conflict("lease_superseded"), also when it names no expected_epoch:
    it must not take the lease back. The item keeps the last CLAIMS_KEPT replaced claims for that."""
    key = model.lease_key(controller)
    lease, = snap.need([key])
    epoch = lease["epoch"] if lease else 0
    held, replaced = (lease or {}).get("claim"), (lease or {}).get("replaced_claims") or []
    if claim is not None and claim == held:
        return WriteSet([], {"controller": controller, "epoch": epoch}, noop=True)
    if (expected_epoch is not None and expected_epoch != epoch) or claim in replaced:
        raise Conflict(epoch, "lease_superseded")
    attrs = {"epoch": epoch + 1, "holder": holder, "since": ctx.at}
    if claim is not None:
        attrs["claim"] = claim
    if held is not None:
        attrs["replaced_claims"] = [*replaced, held][-CLAIMS_KEPT:]
    if lease is None:
        op = Put({"pk": key[0], "sk": key[1], **attrs}, Absent())
    else:
        dropped = ("claim",) if held is not None and claim is None else ()
        op = Update(key, attrs, dropped, Eq("epoch", epoch))
    return WriteSet([op], {"controller": controller, "epoch": epoch + 1}, roles={0: "head"})


def _attempt_live(task_id, attempt, nonce):
    """Worker facts are accepted only from the live attempt: latest, nonce matching, not ended (design 6.2).

    The nonce is required: a fact without one would otherwise pass on the task ID and attempt number
    alone. An attempt item without a nonce (legacy import) fails Eq and so accepts no worker facts."""
    if type(nonce) is not str or not nonce:
        raise Rejected("a worker fact needs the attempt nonce")
    return [Check(model.attempt_key(task_id, attempt), All((Eq("nonce", nonce), Absent("ended_at")))),
            Check(model.head_key(task_id), Eq("attempts_n", attempt))]


def plan_fact(fact, ctx, artifacts=()):
    """Worker writes: only W# and FEED# items are written; controller items are only checked."""
    if type(fact.attempt) is not int or fact.attempt < 1 or not model.TASK_ID.fullmatch(fact.task_id or ""):
        raise Rejected("a fact needs a task ID and a positive attempt")
    model.scan_secrets(fact.body, "body")
    pk = model.worker_pk(fact.task_id, fact.attempt)
    digest = model.sha256_text(fact.body)
    ops = []
    if fact.kind == "MSG":
        if not FACT_KEY.fullmatch(fact.key):
            raise Rejected("message key must be a file-name-safe identifier")
        if len(fact.body.encode()) > model.INBOX_TEXT_LIMIT * 4:
            raise Rejected("inbox message exceeds the size limit")
        ops.append(Put({"pk": pk, "sk": "MSG#" + fact.key, "body": fact.body, "sha256": digest}, Absent()))
    elif fact.kind in WORKER_STATE_KINDS:
        if len(fact.body.encode()) > WORKER_STATE_KINDS[fact.kind]:
            raise Rejected(f"{fact.kind} exceeds {WORKER_STATE_KINDS[fact.kind]} bytes")
        if type(fact.seq) is not int or fact.seq < 1:
            raise Rejected("worker state needs a positive monotonic seq")
        ops.append(Put({"pk": pk, "sk": fact.kind, "body": fact.body, "sha256": digest, "ver": fact.seq},
                       Lt("ver", fact.seq)))
    elif fact.kind == "ENV":
        if len(fact.body.encode()) > model.ENVELOPE_LIMIT:
            raise Rejected(f"envelope exceeds {model.ENVELOPE_LIMIT} bytes")
        if len(artifacts) > 12:
            raise Rejected("an envelope cites at most 12 artifacts")
        ops.append(Put({"pk": pk, "sk": "ENV", "body": fact.body, "sha256": digest}, Absent()))
    else:
        raise Rejected(f"unknown fact kind {fact.kind!r}")
    ops.extend(_attempt_live(fact.task_id, fact.attempt, fact.nonce))
    for sha in artifacts:
        ops.append(Check(model.blob_key(sha), Present()))
    if fact.kind != "HOOK" and fact.kind != "DIG":
        feed = model.feed_key(ctx.now_ms, ctx.new_id())
        ops.append(Put({"pk": feed[0], "sk": feed[1], "kind": fact.kind, "task": fact.task_id,
                        "attempt": fact.attempt, "key": fact.key, "ttl": ctx.now + FEED_TTL}, Absent()))
    for op in ops:
        if not isinstance(op, Check) and not (op.key[0].startswith("W#") or op.key[0].startswith("FEED#")):
            raise AssertionError("a worker plan wrote a controller item")
    return WriteSet(ops, {"key": [pk, ops[0].key[1]], "sha256": digest}, roles={0: "fact", 1: "attempt", 2: "attempt"})


def plan_skills_record(controller, item, snap):
    """Store one attempt's skills record (model.skills_record_item) for the task's owner, unless the stored one was
    received at the same time or later. The first record of a month also lists the month."""
    head_key, key = model.head_key(item["sk"].partition("#")[0]), (item["pk"], item["sk"])
    month_key = model.index_key("SKR", item["pk"].partition("#")[2])
    head, held, month = snap.need([head_key, key, month_key])
    if head is None:
        raise Rejected("unknown task")
    if head["owner"] != controller:
        raise Rejected("mutation requires this task's verified controller owner")
    attempt = int(item["sk"].partition("#")[2])
    if attempt > head["attempts_n"]:   # no condition below: the number of attempts only grows
        raise Rejected(f"the task has no attempt {attempt}")
    response = {"key": list(key)}
    if held is not None and held["ver"] >= item["ver"]:
        if held["ver"] == item["ver"] and held["doc"] != item["doc"]:
            raise Conflict(None, "skills record received at one time with two bodies")
        return WriteSet([], response, noop=True)
    ops = [Put(item, Lt("ver", item["ver"])), Check(head_key, Eq("owner", controller))]
    if month is None:
        ops.append(Put({"pk": month_key[0], "sk": month_key[1], "month": month_key[1]}, Absent()))
    return WriteSet(ops, response, roles={0: "sentinel", 1: "head", 2: "sentinel"})


# ---------------------------------------------------------------------------------------------------------
# LocalLedger: read -> plan -> transact

class LocalLedger:
    def __init__(self, store, *, clock=time.time, new_id=None, sleep=time.sleep, rng=None):
        self.store, self.clock, self.sleep = store, clock, sleep
        self.new_id = new_id or (lambda: secrets.token_hex(16))
        self.rng = rng or random.Random()

    def _ctx(self):
        return context(self.clock, self.new_id)

    def _backoff(self, attempt):
        self.sleep(self.rng.uniform(0, 0.05 * (2 ** attempt)))

    def _snapshot(self, task_id):
        return Snapshot(self.store.query("T#" + task_id), partitions=["T#" + task_id])

    def _run(self, build_snapshot, planner, token):
        """Plan, load what the plan asks for, commit; retry transient failures at most RETRIES times."""
        failures = 0
        snap = build_snapshot()
        while True:
            try:
                writeset = planner(snap)
            except Missing as missing:
                for key in missing.keys:
                    snap.extra[key] = self.store.get(*key)
                continue
            if writeset.noop:
                return writeset, True
            try:
                self.store.transact(writeset.ops, token)
                return writeset, False
            except Cancelled as cancelled:
                roles = {writeset.roles.get(i) for i, r in enumerate(cancelled.reasons) if r == "ConditionalCheckFailed"}
                transient = any(r == "TransactionConflict" for r in cancelled.reasons)
                if not roles and not transient:
                    raise
                failures += 1
                if failures > RETRIES:
                    raise Unavailable("busy", "conflicting writers kept cancelling the transaction") from None
                if transient:
                    self._backoff(failures)
            except Unavailable as unavailable:
                if unavailable.kind not in {"busy", "throttled", "network"}:
                    raise
                failures += 1
                if failures > RETRIES:
                    raise
                self._backoff(failures)
            extra = dict(snap.extra)
            snap = build_snapshot()
            snap.extra.update({key: self.store.get(*key) for key in extra})

    # Controller commands (K1)
    def lease(self, controller, holder="", expected_epoch=None, request_id=None):
        """Take the controller's lease -> Leased(epoch, replayed). With a request_id a resend is safe (plan_lease)."""
        if request_id is not None and not CLAIM_ID.fullmatch(request_id):
            raise Rejected("a lease request_id is 8-64 letters, digits, _ or -")
        if len(holder.encode()) > LEASE_HOLDER_LIMIT:
            raise Rejected(f"holder exceeds {LEASE_HOLDER_LIMIT} bytes")
        model.scan_secrets(holder, "holder")
        key = model.lease_key(controller)
        # A claim is its own replay record in the item. DynamoDB's request token would answer a racing resend as
        # a first success, so a claim sends none.
        token = "lease:" + controller + ":" + str(expected_epoch) if request_id is None else ""
        writeset, replayed = self._run(
            lambda: Snapshot([], {key: self.store.get(*key)}),
            lambda snap: plan_lease(controller, holder, snap, self._ctx(), expected_epoch, request_id), token)
        return Leased(writeset.response["epoch"], replayed)

    def claim_lease(self, controller, holder="", expected_epoch=None):
        return self.lease(controller, holder, expected_epoch).epoch

    def submit(self, cmd):
        ctx = self._ctx()
        writeset, replayed = self._run(lambda: self._snapshot(cmd.task_id), lambda snap: plan(cmd, snap, ctx),
                                       cmd.request_id)
        return Committed(cmd.task_id, writeset.response.get("seq", 0), writeset.response, replayed)

    create = submit

    # Worker facts (K2)
    def _fact(self, fact, artifacts=()):
        ctx = self._ctx()
        writeset = plan_fact(fact, ctx, artifacts)
        key = tuple(writeset.response["key"])
        failures = 0
        while True:
            try:
                self.store.transact(writeset.ops, "")
                return Posted(key)
            except Cancelled as cancelled:
                if any(r == "ConditionalCheckFailed" for r in cancelled.reasons[1:3]):
                    raise Rejected("the attempt is not live or its nonce does not match") from None
                if cancelled.reasons and cancelled.reasons[0] == "ConditionalCheckFailed":
                    existing = self.store.get(*key)
                    if fact.kind in WORKER_STATE_KINDS:
                        if existing is not None and existing.get("ver", 0) >= fact.seq:
                            return Posted(key, existing=True, applied=False)
                    elif existing is not None:
                        if existing["sha256"] == writeset.response["sha256"]:
                            return Posted(key, existing=True, applied=False)
                        raise Conflict(None, "fact key reused with a different body") from None
                if any(r == "ConditionalCheckFailed" for r in cancelled.reasons[3:3 + len(artifacts)]):
                    raise Rejected("an envelope artifact is not a committed blob") from None
                if not any(r == "TransactionConflict" for r in cancelled.reasons):
                    raise
                failures += 1
            except Unavailable as unavailable:
                if unavailable.kind not in {"busy", "throttled", "network"}:
                    raise
                failures += 1
            if failures > RETRIES:
                raise Unavailable("busy", "worker fact could not be committed")
            self._backoff(failures)

    def post(self, fact):
        return self._fact(fact)

    def put_state(self, fact):
        return self._fact(fact)

    def publish_envelope(self, task_id, attempt, nonce, body, artifacts=()):
        return self._fact(Fact(task_id, attempt, nonce, "ENV", "", body), tuple(artifacts))

    def hook_event(self, task_id, attempt, key, line, nonce=None):
        """One hook event line of a live attempt (design 9.4 steps 6-7): at most HOOK_EVENT_LIMIT bytes,
        written only while the attempt exists, is the task's latest and has not ended. With a nonce the
        check is the full _attempt_live one; without, the session-scoped caller is trusted for the nonce.
        A resend with the same key and line is `existing`; the same key with another line is a Conflict."""
        if not FACT_KEY.fullmatch(key or ""):
            raise Rejected("hook event key must be a file-name-safe identifier")
        if len(line.encode()) > HOOK_EVENT_LIMIT:
            raise Rejected(f"hook event exceeds {HOOK_EVENT_LIMIT} bytes")
        model.scan_secrets(line, "line")
        ctx = self._ctx()
        item = {"pk": model.worker_pk(task_id, attempt), "sk": "HE#" + key, "body": line,
                "sha256": model.sha256_text(line), "ttl": ctx.now + HOOK_EVENT_TTL}
        if nonce is None:
            live = [Check(model.attempt_key(task_id, attempt), All((Present(), Absent("ended_at")))),
                    Check(model.head_key(task_id), Eq("attempts_n", attempt))]
        else:
            live = _attempt_live(task_id, attempt, nonce)
        try:
            self.store.transact([Put(item, Absent()), *live], "")
        except Cancelled as cancelled:
            if any(r == "ConditionalCheckFailed" for r in cancelled.reasons[1:3]):
                raise Rejected("the attempt is not live or its nonce does not match") from None
            if cancelled.reasons and cancelled.reasons[0] == "ConditionalCheckFailed":
                existing = self.store.get(item["pk"], item["sk"])
                if existing is not None and existing.get("sha256") != item["sha256"]:
                    raise Conflict(None, "hook event key reused with a different line") from None
                return Posted((item["pk"], item["sk"]), existing=True, applied=False)
            raise
        return Posted((item["pk"], item["sk"]))

    def blob_commit(self, sha256, size, location=""):
        if not model.SHA256.fullmatch(sha256 or ""):
            raise Rejected("blob key must be a sha256")
        if type(size) is not int or size < 0:
            raise Rejected("blob size must be a non-negative integer")
        if len(location.encode()) > BLOB_LOCATION_LIMIT:
            raise Rejected(f"blob location exceeds {BLOB_LOCATION_LIMIT} bytes")
        model.scan_secrets(location, "location")
        key = model.blob_key(sha256)
        return Posted(key, existing=not self.store.put_if_absent(
            {"pk": key[0], "sk": key[1], "size": int(size), "location": location}))

    def inbox_ack(self, controller, lease_epoch, task_id, attempt, message):
        key = model.ack_key(task_id, attempt, message)
        msg = (model.worker_pk(task_id, attempt), "MSG#" + message)
        ctx = self._ctx()
        snap = Snapshot([], {model.lease_key(controller): self.store.get(*model.lease_key(controller))})
        head = self.store.get(*model.head_key(task_id))
        owner_error = "mutation requires this task's verified controller owner"
        if head is None or head["owner"] != controller:
            raise Rejected(owner_error)
        # The owner read above is re-checked at commit (design 6.1 step 2): a handoff that commits
        # between the read and this transaction cancels it, so a former owner cannot ack.
        ops = [Put({"pk": key[0], "sk": key[1], "at": ctx.at}, Absent()), Check(msg, Present()),
               _lease_check(snap, controller, lease_epoch),
               Check(model.head_key(task_id), Eq("owner", controller))]
        try:
            self.store.transact(ops, "")
            return Posted(key)
        except Cancelled as cancelled:
            def failed(index):
                return index < len(cancelled.reasons) and cancelled.reasons[index] == "ConditionalCheckFailed"
            if failed(3):
                raise Rejected(owner_error) from None
            if failed(0):
                return Posted(key, existing=True, applied=False)
            if failed(1):
                raise Rejected("no such unread inbox entry") from None
            raise Conflict(None, "lease_superseded") from None

    def journal(self, day, text, key=None):
        """Append one journal line. key (`<epoch ms>#<id>`, chosen by the writer as for K2 facts) makes the
        append idempotent: a resend with the same key and text is `existing`, with other text a Conflict.
        Without a key the server picks one, so a resend appends a second line."""
        if not DAY.fullmatch(day or ""):
            raise Rejected("journal day is YYYY-MM-DD")
        if len(text.encode()) > JOURNAL_TEXT_LIMIT:
            raise Rejected(f"journal text exceeds {JOURNAL_TEXT_LIMIT} bytes")
        model.scan_secrets(text, "text")
        ctx = self._ctx()
        if key is None:
            key = f"{ctx.now_ms:013d}#{ctx.new_id()}"
        elif not JOURNAL_KEY.fullmatch(key):
            raise Rejected("journal key is <13-digit epoch ms>#<8-64 letters, digits, _ or ->")
        item = {"pk": model.journal_pk(day), "sk": "N#" + key, "text": text + "\n"}
        index = model.index_key("JOURNAL", day)
        self.store.put_if_absent({"pk": index[0], "sk": index[1], "day": day})
        if not self.store.put_if_absent(item):
            existing = self.store.get(item["pk"], item["sk"])
            if existing is not None and existing.get("text") == item["text"]:
                return Posted((item["pk"], item["sk"]), existing=True, applied=False)
            raise Conflict(None, "journal key reused with a different text")
        return Posted((item["pk"], item["sk"]))

    def skills_record(self, controller, record):
        """Store the skills record of one received attempt. applied is False when a record received at the same time
        or later is already stored, so a resend and a late older receive both change nothing."""
        item = model.skills_record_item(record)
        writeset, held = self._run(lambda: Snapshot([]), lambda snap: plan_skills_record(controller, item, snap), "")
        return Posted(tuple(writeset.response["key"]), existing=held, applied=not held)

    # Reads: strongly consistent, base table only
    def _events(self, task_id):
        events = [json.loads(item["doc"]) for item in self.store.query("T#" + task_id, prefix="EV#")]
        if not events:
            raise Rejected("unknown task")
        return events

    def task(self, task_id):
        return model.project(self._events(task_id))

    def record(self, task_id):
        """The task with the seq it is at and its digest (model.task_digest). The seq is the last replayed event's,
        so the two always belong together; as a save's expected_seq it makes the read a compare-and-swap."""
        events = self._events(task_id)
        task = model.project(events)
        return {"task_id": task_id, "seq": events[-1]["seq"], "sha256": model.task_digest(task), "task": task}

    def task_list(self, after=None, limit=500):
        """One page of the ids of every task the store holds (IDX#TASK), ascending. next is the last id of the page
        when more follow, else None; pass it as after."""
        if after is not None and after > "\U0010ffff":
            return {"tasks": [], "next": None}   # past every id; DynamoDB refuses such a range, SQLite finds nothing
        partition = model.index_key("TASK", "")[0]
        ids = [item["sk"] for item in self.store.query(partition, start=after, limit=limit + 1)]
        page = ids[:limit]
        return {"tasks": page, "next": page[-1] if len(ids) > limit else None}

    def skills_records(self, month, after=None, limit=model.SKILLS_PAGE_DEFAULT):
        """One page of the skills records of the attempts created in month (YYYY-MM), by task and attempt. next is the
        `after` of the next page, None on the last one."""
        if not isinstance(month, str) or not model.MONTH.fullmatch(month):
            raise Rejected("month is YYYY-MM")
        if after is not None and not model.SKILLS_RECORD_SK.fullmatch(after):
            raise Rejected("after is the next of an earlier page")
        if type(limit) is not int or not 1 <= limit <= model.SKILLS_PAGE_MAX:
            raise Rejected(f"limit is 1 to {model.SKILLS_PAGE_MAX}")
        rows = self.store.query(model.skills_month_pk(month), start=after, limit=limit + 1)
        page = rows[:limit]
        return {"records": [json.loads(row["doc"]) for row in page],
                "next": page[-1]["sk"] if len(rows) > limit else None}

    def head(self, task_id):
        return self.store.get(*model.head_key(task_id))

    def live(self, owner):
        return self.store.query("O#" + owner, prefix="L#")

    def done(self, month, after=None):
        return self.store.query("DONE#" + month, start=after)

    def open_prs(self, repo=None):
        return self.store.query("PR#OPEN", prefix=(repo + "#") if repo else "")

    def facts(self, task_id, attempt, kind="", after=None):
        return self.store.query(model.worker_pk(task_id, attempt), prefix=kind, start=after)

    def inbox(self, task_id, attempt):
        acked = {item["sk"].split("#", 2)[2] for item in self.store.query("T#" + task_id, prefix=f"ACK#{attempt:04d}#")}
        return [item for item in self.facts(task_id, attempt, "MSG#") if item["sk"][4:] not in acked]

    def journal_lines(self, day):
        return self.store.query(model.journal_pk(day))

    def changes(self, cursor=None, max_hours=None):
        """At-least-once change feed (design 7.2): re-read an overlap window and drop keys already seen.

        max_hours bounds the hourly FEED# partitions one call reads. A call that stops early returns
        "more": true and a cursor at the end of what it read (less the overlap window), so the next call
        continues from there; nothing is skipped and the cost of one call is at most max_hours queries."""
        ctx = self._ctx()
        cursor = cursor or {"ms": ctx.now_ms - FEED_WINDOW_MS, "seen": []}
        if (not isinstance(cursor, dict) or type(cursor.get("ms")) is not int or cursor["ms"] < 0
                or not isinstance(cursor.get("seen", []), list)
                or not all(type(sk) is str and FEED_MS.fullmatch(sk[:13]) for sk in cursor.get("seen", []))):
            raise Rejected("cursor is {ms: int, seen: [feed keys]}")
        if ctx.now_ms - cursor["ms"] > 2 * 86400 * 1000:
            return [], {"ms": ctx.now_ms, "seen": [], "refresh": True}
        start = cursor["ms"] - FEED_WINDOW_MS   # >= 0: an older cursor took the refresh branch above
        seen = set(cursor.get("seen", []))
        hour_ms = 3600 * 1000
        hours = list(range(start - start % hour_ms, ctx.now_ms + 1, hour_ms))
        more = max_hours is not None and len(hours) > max_hours
        if more:
            hours = hours[:max_hours]
        found = []
        for hour in hours:
            pk = model.feed_key(hour, "x")[0]
            found.extend(item for item in self.store.query(pk, start=f"{start:013d}") if item["sk"] not in seen)
        newest = max([cursor["ms"]] + [int(item["sk"][:13]) for item in found])
        if more:
            newest = max(newest, hours[-1] + hour_ms - FEED_WINDOW_MS)
        keep = sorted({sk for sk in seen | {item["sk"] for item in found} if int(sk[:13]) >= newest - FEED_WINDOW_MS})
        result = {"ms": newest, "seen": keep}
        if more:
            result["more"] = True
        return found, result


# ---------------------------------------------------------------------------------------------------------
# Items (unified ledger, plan section 4.2): the secretary's items as a second record kind beside the tasks.
#
# On an ItemStore an item is ITEM#<item_id> with HEAD {"item", "seq"} and one EV#<seq> {"doc"} per event, an
# IDX#ITEM entry, and one IDX#ITEMLOG entry per event in the order the events were appended (model.item_log_key).
# item_store_append writes all of them in one transaction under the HEAD seq condition. The files backend keeps the
# same events as the lines of <root>/items/events.jsonl (ledger_store.FileItemLog); ledger_import and ledger_export
# carry them between the two, line order included.

def item_store_events(store, item_id=None):
    """The item events an ItemStore holds: one item's in seq order, or every item's in the order they were appended."""
    if item_id is not None:
        return [json.loads(row["doc"]) for row in store.query("ITEM#" + item_id, prefix="EV#")]
    events = []
    for row in store.query("IDX#ITEMLOG"):
        stored = store.get(*model.item_event_key(row["item"], row["seq"]))
        if stored is None:
            raise Rejected(f"item log names a missing event {row['item']} seq {row['seq']}")
        events.append(json.loads(stored["doc"]))
    return events


def item_store_ids(store):
    return [row["item"] for row in store.query("IDX#ITEM")]


def item_store_append(store, event, expected_seq):
    """Append one validated item event to an ItemStore: Conflict when the item is no longer at expected_seq."""
    model.validate_item_event(event)
    item_id, seq = event["item_id"], event["seq"]
    if seq != expected_seq + 1:
        raise Rejected("an item event follows the item's current seq")
    last = store.query("IDX#ITEMLOG", reverse=True, limit=1)
    position = int(last[0]["sk"]) + 1 if last else 1
    head, ev, log = model.item_head_key(item_id), model.item_event_key(item_id, seq), model.item_log_key(position)
    ops = [Put({"pk": ev[0], "sk": ev[1], "doc": model.event_doc(event)}, Absent()),
           Put({"pk": log[0], "sk": log[1], "item": item_id, "seq": seq}, Absent()),
           Put({"pk": head[0], "sk": head[1], "item": item_id, "seq": seq},
               Absent() if expected_seq == 0 else Eq("seq", expected_seq))]
    if expected_seq == 0:
        index = model.index_key("ITEM", item_id)
        ops.append(Put({"pk": index[0], "sk": index[1], "item": item_id}, Absent()))
    try:
        store.transact(ops)
    except Cancelled:
        current = store.get(*head)
        raise Conflict(current["seq"] if current else 0, "item_conflict") from None


class ItemLedger:
    """Open, update, close and mark seen the items of one store (ledger_store.FileItemLog or sqlite_store.SqliteStore,
    which keep item events through item_events and append_item_event).

    Each write reads the item's events under the store's ledger lock, builds the next event, replays it with
    model.apply_item (lifecycle and field shapes), checks model.item_violations (GT20, GT26) and appends it; then,
    outside the lock, it hands the event and the item after it to on_saved (the client's metadata mirror, when the
    host enables one; ledger_store.open_items). Writes raise model.ItemRejected (UnknownItem, ClosedItem, or with a
    gate) and never write a refused event."""

    def __init__(self, store, *, clock=None, rng=None, on_saved=None):
        self.store = store
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.rng = rng or random.SystemRandom()
        self.on_saved = on_saved

    def stamp(self):
        return self.clock().isoformat(timespec="seconds")

    def items(self):
        """item_id -> projection, every item, closed ones included."""
        return model.project_items(self.store.item_events())

    def item(self, item_id):
        return model.project_item(self.store.item_events(item_id)) or None

    def events(self, item_id=None):
        return self.store.item_events(item_id)

    def _fresh_id(self, at):
        """A new item id (it-YYYYMMDD-xxxx, the day of at) that no event uses yet: 16 random bits per day."""
        taken = {event["item_id"] for event in self.store.item_events()}
        day = at[0:4] + at[5:7] + at[8:10]
        for _ in range(64):
            candidate = f"it-{day}-{self.rng.getrandbits(16):04x}"
            if candidate not in taken:
                return candidate
        raise model.ItemRejected("no free item id for today")

    def _write(self, event_type, item_id, fields, at):
        at = at or self.stamp()
        fields = {name: value for name, value in fields.items() if value is not None}
        with self.store.lock():
            if item_id is None:
                item_id = self._fresh_id(at)
            if not isinstance(item_id, str) or not model.ITEM_ID.fullmatch(item_id):
                raise model.ItemRejected("invalid item ID")
            events = self.store.item_events(item_id)
            before = model.project_item(events)
            event = model.make_item_event(event_type, item_id, len(events) + 1, at=at, fields=fields)
            after = model.apply_item(before, event)
            for gate, message in model.item_violations(event, before, after):
                raise model.ItemRejected(message, gate=gate)
            self.store.append_item_event(event, len(events))
        if self.on_saved is not None:
            self.on_saved(event, after)
        return after

    def open(self, kind, title, *, item_id=None, at=None, **fields):
        """item-open with the secretary's defaults: the kind's state and next action, and since = at."""
        at = at or self.stamp()
        fields = {"kind": kind, "title": title, **{name: value for name, value in fields.items() if value is not None}}
        fields.setdefault("state", model.ITEM_DEFAULT_STATE.get(kind))
        if kind in model.ITEM_DEFAULT_NEXT_ACTION:
            fields.setdefault("next_action", model.ITEM_DEFAULT_NEXT_ACTION[kind])
        fields.setdefault("since", at)
        return self._write("item-open", item_id, fields, at)

    def update(self, item_id, *, at=None, **fields):
        return self._write("item-update", item_id, fields, at)

    def close(self, item_id, reason, *, state="done", result_link=None, seen_at=None, at=None):
        return self._write("item-close", item_id, {"state": state, "close_reason": reason, "result_link": result_link,
                                                   "seen_at": seen_at}, at)

    def seen(self, item_id, *, at=None):
        """The owner saw a finished item: item-seen, allowed only after item-close."""
        return self._write("item-seen", item_id, {}, at)
