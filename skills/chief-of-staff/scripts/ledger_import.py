#!/usr/bin/env python3
"""Import a file ledger (a frozen copy of COS_STATE_DIR) into an ItemStore (ledger design 4.5, M3).

Each task becomes seq 1 `imported` (its task.json fields, history emptied, plus the file's sha256) and
one `imported-entry` event per history entry, so project(events) renders back to the same task.json bytes.
A task whose fields exceed one event's payload cap starts its largest lists empty in seq 1, and `imported-entry`
appends carry their entries between seq 1 and the history (ledger_model.snapshot_changes).
Inbox, checklist, hook state and events, digest and envelope files become W# items; check evidence files
inside the task directory become local blobs with a FILE# reference; lineage chains are copied line for
line into LIN#; linear-*.json become REC#linear; journal days become J# lines; the item records
(<root>/items/events.jsonl) become ITEM# events in their line order (local mode only); the skills records
(<root>/skills-records/<month>.jsonl) become SKR# items.

Every item key is derived from what it imports ((task, history index), (task, file name), (origin, line)),
every write is a conditional put-if-absent, and a task's HEAD is written last. A second run therefore adds
0 items, and a run that stopped anywhere is completed by the next one (C9).

Usage: ledger_import.py --from <state dir> --to sqlite:<path> [--blobs <dir>] [--receipt <file>]
       ledger_import.py --from secretary:<DESKSTACK_HOME>/ledger.jsonl --to files:<ledger root>|sqlite:<path>
       ledger_import.py --from <state dir> --to remote:<config.json> [--loop] [--manifest <file>]
                        [--max-requests N] [--deadline SECONDS] [--ttl-seconds N] [--receipt <file>]
The importer reads the source and never writes, locks or deletes anything in it.

Remote mode (M5, design 13): the same items go to the control function's `import` command, at most 100 per
request, signed with SigV4 as the cos-ledger-controller role (aws_creds.RoleSession). The function puts each
item only if it is absent (import_items, the same code the local mode runs), so the import stays idempotent on
the server. Every task's items carry a guard (its task.json sha256): the server refuses the task whole when
its imported snapshot came from other bytes, so a changed task never gets events past an older HEAD. A local
manifest, committed after every request, remembers what the server already holds, so a 5-minute loop sends
only new items; --max-requests and --deadline bound one run, and the next run continues where it stopped.
--loop (the timer) imports only quiescent terminal tasks.
"""

import argparse
import base64
import http.client
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import ledger_model as model
import sigv4
from item_store import Absent, Cancelled, MAX_OPERATIONS, Put, SqliteItemStore, item_size, validate_item

ITEMS_DIR, ITEM_LOG = "items", "events.jsonl"   # ledger_store.ITEMS_DIR and ITEM_LOG (the Lambda bundle has no ledger_store)

SKILLS_DIR = "skills-records"   # <month>.jsonl: the skills records as ledger_export writes them

TASK_DIR = re.compile(r"[a-f0-9]{16}")
WORKER_FILES = {
    re.compile(r"checklist-([0-9]+)\.json"): "CHK",
    re.compile(r"state-([0-9]+)\.json"): "HOOK",
    re.compile(r"digest-([0-9]+)\.json"): "DIG",
    re.compile(r"envelope-([0-9]+)\.json"): "ENV",
    re.compile(r"events-([0-9]+)\.jsonl"): "HEF",
}
INBOX_ATTEMPT = re.compile(r"([0-9]+)-")
RECORDS = {"linear-parents.json": "parents", "linear-projects.json": "projects"}
IMPORT_ACTOR = "import"
CONTROLLER_ROLE = "cos-ledger-controller"
CONTROLLER_CALLER = re.compile(r"arn:aws:sts::[0-9]{12}:assumed-role/" + CONTROLLER_ROLE + r"/[A-Za-z0-9+=,.@_-]{2,64}")
REQUEST_BYTES = 3 * 1024 * 1024     # below the function URL's 6 MB request limit and the 4 MB transaction limit
# design 4.4: work hosts never reach AWS. Which hosts are work hosts is the host-local work-host overlay that
# cos_site.py reads; load_remote_config loads cos_site.py only on the client (the Lambda bundle has none).
RETRIES = 3
REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]")
FUNCTION_URL_HOST = r"[a-z0-9]{32}\.lambda-url\.{region}\.on\.aws"
CONTROLLER_ROLE_ARN = re.compile(r"arn:aws:iam::[0-9]{12}:role/" + CONTROLLER_ROLE)
LOOP_QUIET_SECONDS = 600


def body_attrs(raw):
    """A file's bytes as item attributes: text when it is UTF-8, base64 otherwise, plus its sha256."""
    try:
        attrs = {"body": raw.decode("utf-8")}
    except UnicodeDecodeError:
        attrs = {"body": base64.b64encode(raw).decode("ascii"), "enc": "b64"}
    attrs["sha256"] = hashlib.sha256(raw).hexdigest()
    attrs["size"] = len(raw)
    return attrs


def body_bytes(item):
    if item.get("enc") == "b64":
        return base64.b64decode(item["body"])
    return item["body"].encode("utf-8")


def task_events(task, raw):
    """The imported event log of one task.json: seq 1 snapshot, the appends that complete a snapshot too large for
    one event (model.snapshot_changes), then one event per history entry."""
    source_sha = hashlib.sha256(raw).hexdigest()
    at = task.get("created_at") or ""
    changes, parts = model.snapshot_changes(task)
    events = [model.make_event("imported", task["id"], 1, request_id="import:" + source_sha[:32],
                               actor=IMPORT_ACTOR, at=at, changes=changes)]
    for index, part in enumerate(parts):
        events.append(model.make_event("imported-entry", task["id"], len(events) + 1,
                                       request_id=f"import:{source_sha[:32]}:part-{index}", actor=IMPORT_ACTOR, at=at,
                                       changes=part))
    for index, entry in enumerate(task.get("history") or []):
        events.append(model.make_event("imported-entry", task["id"], len(events) + 1,
                                       request_id=f"import:{source_sha[:32]}:{index}", actor=IMPORT_ACTOR,
                                       at=entry.get("at", at) if isinstance(entry, dict) else at, history=[entry]))
    return events, source_sha


def evidence_paths(task):
    """Check evidence files that live inside the task's own directory, as paths relative to it."""
    paths = set()
    marker = "/" + task["id"] + "/"
    for attempt in task.get("attempts") or []:
        for check in attempt.get("checks") or []:
            name = check.get("file") or ""
            if marker in name:
                paths.add(name.split(marker, 1)[1])
    return sorted(paths)


def write_blob(blob_dir, raw, sha):
    target = Path(blob_dir) / "sha256" / sha[:2] / sha
    if target.exists():
        return target
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".blob-", dir=target.parent)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    return target


def existing_result(item, current):
    return {"status": "existing", "same": current == item, "held_by": current.get("task") if current else None}


def _chunks(items, limit=MAX_OPERATIONS, budget=REQUEST_BYTES):
    """Consecutive runs of at most `limit` items and about `budget` bytes of canonical JSON."""
    chunk, size = [], 0
    for item in items:
        weight = item_size(item) + 2
        if chunk and (len(chunk) >= limit or size + weight > budget):
            yield chunk
            chunk, size = [], 0
        chunk.append(item)
        size += weight
    if chunk:
        yield chunk


def guard_holds(store, guard):
    """A task's import guard: the server's EV#1 (the imported snapshot) must come from the same task.json
    bytes the client read, or be absent. A task whose file changed after an earlier (possibly partial)
    import is refused whole, so no run can add events past an older HEAD or a HEAD over an older snapshot
    (review B2)."""
    if not guard:
        return True
    first = store.get(*model.event_key(guard["task"], 1))
    return first is None or first.get("source_sha256") == guard["source_sha256"]


def sendable(key, attrs):
    """True when an item passes the client-side checks RemoteSink applies before sending."""
    try:
        item = {"pk": key[0], "sk": key[1], **attrs}
        validate_item(item)
        model.scan_secrets(item, "item")
    except model.Rejected:
        return False
    return True


def valid_guard(guard):
    return (guard is None or (isinstance(guard, dict) and set(guard) == {"task", "source_sha256"}
            and isinstance(guard["task"], str) and model.TASK_ID.fullmatch(guard["task"]) is not None
            and isinstance(guard["source_sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", guard["source_sha256"])))


def import_items(store, items, guard=None):
    """Put each item only if its key is absent; never overwrite. One result per item, in order:
    {"status": "added"} or {"status": "existing", "same": bool, "held_by": task}; every item is
    {"status": "changed"} when the task guard does not hold (nothing is written then).

    Absent items go in transactions of at most 100 puts, each under an Absent condition. A cancelled
    transaction (another writer created one of its items meanwhile) falls back to one conditional put per
    item, so the result never depends on the batching. The local mode and the control function's `import`
    command both run this function, so they keep the same idempotency."""
    if not guard_holds(store, guard):
        return [{"status": "changed"} for _item in items]
    results = [None] * len(items)
    absent = []
    for index, item in enumerate(items):
        current = store.get(item["pk"], item["sk"])
        if current is None:
            absent.append(index)
        else:
            results[index] = existing_result(item, current)
    position = 0
    for chunk in _chunks([items[index] for index in absent]):
        indexes = absent[position:position + len(chunk)]
        position += len(chunk)
        try:
            store.transact([Put(item, Absent()) for item in chunk])
            for index in indexes:
                results[index] = {"status": "added"}
        except Cancelled:
            for index, item in zip(indexes, chunk):
                if store.put_if_absent(item):
                    results[index] = {"status": "added"}
                else:
                    results[index] = existing_result(item, store.get(item["pk"], item["sk"]))
    return results


def settled(task):
    """A task in a terminal state whose report was delivered: the only tasks the shadow loop imports."""
    return task.get("state") in model.TERMINAL and not task.get("report_pending", True)


def _entry_times(folder):
    """lstat times of a folder and its direct entries; never follows a symlink (a dangling one is fine)."""
    times = [os.lstat(folder).st_mtime]
    with os.scandir(folder) as entries:
        times.extend(entry.stat(follow_symlinks=False).st_mtime for entry in entries)
    return times


def quiescent(task_dir, task, now, quiet_seconds):
    """The shadow loop's selection (review B2): a settled task whose files have not changed for
    quiet_seconds. Live tasks reach the service through dual write (M6) and the final quiesced import at
    the authority flip, never through this loop.

    Only what the importer reads is looked at, by lstat (review NB1, NB2): the task dir and its direct
    entries (task.json, worker files), inbox/ and inbox/read/, and the evidence files. Worker trees can
    hold tens of thousands of files and the importer reads none of them, so they are never walked. An
    OSError (permissions, a dir removed while scanned) is the caller's per-task skip."""
    if not settled(task):
        return False
    times = _entry_times(task_dir)
    for folder in (task_dir / "inbox", task_dir / "inbox" / "read"):
        if folder.is_dir() and not folder.is_symlink():
            times.extend(_entry_times(folder))
    for rel in evidence_paths(task):
        try:
            times.append(os.lstat(task_dir / rel).st_mtime)
        except FileNotFoundError:
            continue   # the importer skips a missing evidence file too
    return max(times) <= now - quiet_seconds


class Importer:
    def __init__(self, store, blob_dir=None, *, sink=None, ttl=None, loop=False, now=None,
                 quiet_seconds=LOOP_QUIET_SECONDS, manifest=None, stop=None):
        """store: an ItemStore for the local mode; sink: a callable (items, guard) -> results (RemoteSink)
        for the remote mode. ttl (epoch seconds) is stamped on every item, for the smoke namespace
        (design 4.6). loop=True is the 5-minute shadow loop: only quiescent terminal tasks (quiescent()),
        and none of the shared mutable items (lineage heads, Linear parents, records, today's journal),
        which wait for the quiesced import at the authority flip.
        manifest (loop mode): a task it records as imported, or refused as changed, with the same
        task.json sha256 is passed over after reading task.json alone; the scan resumes at its cursor.
        stop: a callable that is true once the run's budget is spent; checked before every task, so the
        local scan is bounded by --deadline too (review NB2)."""
        self.store, self.blob_dir, self.ttl = store, blob_dir, ttl
        self.sink = sink or (lambda items, guard=None: import_items(self.store, items, guard))
        self.loop, self.now, self.quiet_seconds = loop, now, quiet_seconds
        self.manifest, self.stop = manifest, stop
        self.added, self.existing = Counter(), Counter()
        self.conflicts, self.errors = [], []
        self.skipped_live, self.changed, self.skipped_error = [], [], []
        self.passed = 0
        self.pending = []

    def put(self, key, attrs, kind):
        """Queue one item; flush() writes it only if absent. Nothing is ever overwritten."""
        item = {"pk": key[0], "sk": key[1], **attrs}
        if self.ttl is not None:
            item["ttl"] = self.ttl
        self.pending.append((item, kind))

    def _existing(self, item, kind, result):
        self.existing[kind] += 1
        if not result["same"] and kind not in {"pane"}:
            self.conflicts.append({"kind": kind, "key": [item["pk"], item["sk"]],
                                   "held_by": result.get("held_by"), "wanted_by": item.get("task")})

    def flush(self, guard=None):
        """Send the queued items to the sink once each (a key queued twice counts as existing). Returns
        False when the task guard refused them (nothing was written)."""
        queued, self.pending = self.pending, []
        first = {}
        for item, kind in queued:
            key = (item["pk"], item["sk"])
            if key in first:
                self._existing(item, kind, existing_result(item, first[key][0]))
            else:
                first[key] = (item, kind)
        entries = list(first.values())
        if not entries:
            return True
        results = self.sink([item for item, _kind in entries], guard=guard)
        if any(result["status"] == "changed" for result in results):
            self.changed.append(guard["task"] if guard else None)
            return False
        for (item, kind), result in zip(entries, results):
            if result["status"] == "added":
                self.added[kind] += 1
            elif result["status"] == "existing":
                self._existing(item, kind, result)
            else:
                self.errors.append({"key": [item["pk"], item["sk"]], "kind": kind,
                                    "error": result.get("reason", result["status"])})
        return True

    def task(self, root, task_dir):
        raw = (task_dir / "task.json").read_bytes()
        done = self.loop and self.manifest and self.manifest.done(task_dir.name, hashlib.sha256(raw).hexdigest())
        if done == "changed":
            self.changed.append(task_dir.name)
            return None
        if done:
            self.passed += 1
            return None
        try:
            task = json.loads(raw)
        except ValueError:
            self.errors.append({"task": task_dir.name, "error": "task.json is not JSON (being written?)"})
            return None
        if not isinstance(task, dict) or task.get("id") != task_dir.name:
            self.errors.append({"task": task_dir.name, "error": "task.json id differs from its directory"})
            return None
        if self.loop and not (settled(task) and quiescent(task_dir, task, self.now if self.now is not None
                                                          else time.time(), self.quiet_seconds)):
            self.skipped_live.append(task["id"])
            return None
        events, source_sha = task_events(task, raw)
        if model.render_task(model.project(events)) != raw:
            self.errors.append({"task": task["id"], "error": "task.json is not in tasks.py's save format"})
        tid = task["id"]
        guard = {"task": tid, "source_sha256": source_sha}
        errors_before, conflicts_before = len(self.errors), len(self.conflicts)
        if self.store is None and not sendable(model.event_key(tid, 1), {"doc": model.event_doc(events[0]),
                                                                       "source_sha256": source_sha}):
            # The guard rests on EV#1: without it on the server, later events could land unguarded (review N-a).
            self.errors.append({"task": tid, "error": "the imported snapshot (EV#1) is withheld; task not sent"})
            return None
        for event in events:
            self.put(model.event_key(tid, event["seq"]), {"doc": model.event_doc(event),
                     **({"source_sha256": source_sha} if event["seq"] == 1 else {})}, "event")
        seq = len(events)
        for key, attrs in model.owned_index(tid, task, seq).items():
            self.put(key, attrs, "linear-child" if key[0] == "U#LINEAR" else "index")
        for pane in sorted(model.bound_panes(task)):
            for owner in sorted(model.owners_of(task)):
                self.put(model.pane_key(owner, pane), {"task": tid, "attempt": 0}, "pane")
        read = task_dir / "inbox" / "read"
        for path in sorted(read.iterdir()) if read.is_dir() else []:
            if path.is_file():
                number = int(INBOX_ATTEMPT.match(path.name).group(1)) if INBOX_ATTEMPT.match(path.name) else 0
                self.put(model.ack_key(tid, number, path.name), {"at": "imported"}, "ack")
        partitions = set()
        for kind, number, name, raw_file in self.worker_files(task_dir):
            partitions.add(number)
            pk = model.worker_pk(tid, number)
            attrs = body_attrs(raw_file)
            if kind == "MSG":
                self.put((pk, "MSG#" + name), attrs, "message")
            elif kind == "HEF":
                lines = raw_file.decode("utf-8").splitlines(keepends=True)
                for index, line in enumerate(lines):
                    self.put((pk, f"HE#{index:06d}"), {"body": line}, "hook-event")
                self.put((pk, "HEF"), {"lines": len(lines), "sha256": attrs["sha256"], "size": attrs["size"]},
                         "hook-events-file")
            else:
                if kind in model_state_kinds():
                    attrs["ver"] = 1
                self.put((pk, kind), attrs, kind.lower())
        for number in sorted(partitions):
            self.put(("T#" + tid, f"WP#{number:04d}"), {"attempt": number}, "worker-partition")
        for rel in evidence_paths(task):
            source = task_dir / rel
            if not source.is_file():
                continue
            data = source.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            if self.blob_dir:
                write_blob(self.blob_dir, data, sha)
                self.put(model.blob_key(sha), {"size": len(data), "location": "local"}, "blob")
            self.put(("T#" + tid, "FILE#" + rel), {"sha256": sha, "size": len(data)}, "evidence")
        if not self.flush(guard):
            return None
        self.put(model.head_key(tid), model.head_attrs(task, seq), "head")
        if not self.flush(guard):
            return None
        if self.loop and self.manifest and (len(self.errors), len(self.conflicts)) == (errors_before, conflicts_before):
            self.manifest.record_imported(tid, source_sha)
        return task

    def worker_files(self, task_dir):
        inbox = task_dir / "inbox"
        if inbox.is_dir():
            for folder in (inbox, inbox / "read"):
                if not folder.is_dir():
                    continue
                for path in sorted(folder.iterdir()):
                    if path.is_file() and not path.name.startswith("."):
                        match = INBOX_ATTEMPT.match(path.name)
                        yield "MSG", int(match.group(1)) if match else 0, path.name, path.read_bytes()
        for path in sorted(task_dir.iterdir()):
            for pattern, kind in WORKER_FILES.items():
                match = pattern.fullmatch(path.name)
                if match and path.is_file():
                    yield kind, int(match.group(1)), path.name, path.read_bytes()

    def lineage(self, root, tasks):
        folder = root / ".quota-lineage"
        if not folder.is_dir():
            return
        members_by_origin = {}
        for task in tasks:
            if task.get("origin"):
                members_by_origin.setdefault(model.lineage_origin_key(task["origin"]), set()).add(task["id"])
        by_id = {task["id"]: task for task in tasks}
        for path in sorted(folder.glob("*.jsonl")):
            origin_key = path.stem
            raw = path.read_bytes()
            lines = raw.decode("utf-8").splitlines(keepends=True)
            chain_head, entries = None, []
            try:
                entries, heads = model.verify_lineage_chain(lines)
                chain_head = heads[-1] if heads else None
            except (model.Rejected, ValueError, KeyError, TypeError) as error:
                self.errors.append({"lineage": origin_key, "error": str(error)})
            members = set(members_by_origin.get(origin_key, set()))
            for task_id in list(members):
                members.update((by_id[task_id].get("lineage") or {}).get("members") or [])
            attempts = {task_id: [a.get("number") for a in by_id[task_id].get("attempts") or []]
                        for task_id in members if task_id in by_id}
            for index, line in enumerate(lines, 1):
                self.put(model.lineage_entry_key(origin_key, index),
                         {"line": line, "sha256": hashlib.sha256(line.encode()).hexdigest()}, "lineage-entry")
            self.put(model.lineage_head_key(origin_key), {
                "origin_key": origin_key, "spent_keys": model.lineage_spent_keys(attempts, entries),
                "members": sorted(members), "chain_head": chain_head, "entries": len(lines), "ver": 1,
                "sha256": hashlib.sha256(raw).hexdigest()}, "lineage")
            self.put(model.index_key("LIN", origin_key), {"origin_key": origin_key}, "index")

    def linear_parents(self, tasks):
        parents = {}
        for task in tasks:
            link = task.get("linear") or {}
            if link.get("parent"):
                parents.setdefault(link["parent"], set()).add(task["id"])
        for parent, members in sorted(parents.items()):
            self.put(model.linear_parent_key(parent), {"tasks": sorted(members), "ver": 1}, "linear-parent")

    def items(self, root):
        """<root>/items/events.jsonl (the item records, plan section 4.2): each line as ITEM#<item>/EV#<seq> holding
        its text, its place in IDX#ITEMLOG, each item's IDX#ITEM entry and, once those are written, its HEAD. Local
        mode only: the remote mode sends no item, since an item's text never leaves the host (decision 23); the
        client's item mirror sends metadata alone (ledger_client.item_mirror_request)."""
        if self.store is None:
            return
        path = root / ITEMS_DIR / ITEM_LOG
        if not path.is_file():
            return
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
            if not text.endswith("\n"):
                raise ValueError("the item log ends in a torn line")
            lines = text.splitlines(keepends=True)
            events = [json.loads(line) for line in lines]
            heads = {item_id: len(rows) for item_id, rows in item_events_by_id(events).items()}
            model.project_items(events)
        except (ValueError, KeyError, TypeError, model.Rejected) as error:
            self.errors.append({"items": str(path.relative_to(root)), "error": str(error)})
            return
        for position, (line, event) in enumerate(zip(lines, events), 1):
            self.put(model.item_event_key(event["item_id"], event["seq"]), {"doc": line[:-1]}, "item-event")
            self.put(model.item_log_key(position), {"item": event["item_id"], "seq": event["seq"]}, "item-log")
        for item_id in heads:
            self.put(model.index_key("ITEM", item_id), {"item": item_id}, "index")
        self.flush()
        for item_id, seq in heads.items():
            self.put(model.item_head_key(item_id), {"item": item_id, "seq": seq}, "item-head")
        self.flush()

    def skills_records(self, root):
        """<root>/skills-records/<month>.jsonl: each line as its SKR# item. A file that the export would not write
        (a torn line, a record that is refused, out of order or of another month) is an error and imports nothing."""
        for path in sorted((root / SKILLS_DIR).glob("*.jsonl")):
            raw = path.read_bytes()
            try:
                # Split at "\n" alone: a JSON string may hold the other characters str.splitlines splits at.
                items = [model.skills_record_item(json.loads(line)) for line in raw.decode("utf-8").split("\n")[:-1]]
                if raw != skills_file(items) or {item["pk"] for item in items} != {model.skills_month_pk(path.stem)}:
                    raise model.Rejected("not in the form that the export writes")
            except (ValueError, model.Rejected) as error:
                self.errors.append({"skills_records": str(path.relative_to(root)), "error": str(error)})
                continue
            for item in items:
                self.put((item["pk"], item["sk"]), {"doc": item["doc"], "ver": item["ver"]}, "skills-record")
            self.put(model.index_key("SKR", path.stem), {"month": path.stem}, "index")

    def records(self, root):
        for name, key in RECORDS.items():
            path = root / name
            if path.is_file():
                self.put(model.record_key(key), body_attrs(path.read_bytes()), "record")

    def journal(self, root):
        folder = root / "journal"
        if not folder.is_dir():
            return
        for path in sorted(folder.glob("*.md")):
            day = path.stem
            lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
            for index, line in enumerate(lines, 1):
                self.put((model.journal_pk(day), f"L#{index:06d}"), {"text": line}, "journal")
            self.put(model.index_key("JOURNAL", day), {"day": day}, "index")

    def run(self, root):
        root = Path(root)
        tasks = []
        task_dirs = sorted(path for path in root.iterdir() if TASK_DIR.fullmatch(path.name))
        cursor = self.manifest.cursor if self.loop and self.manifest else None
        if cursor:   # resume where the last run's budget ended, then wrap around
            task_dirs = [path for path in task_dirs if path.name >= cursor] + \
                        [path for path in task_dirs if path.name < cursor]
        for task_dir in task_dirs:
            if self.stop and self.stop():
                if self.loop and self.manifest:
                    self.manifest.record_cursor(task_dir.name)
                raise BudgetSpent("scan")
            try:
                if not (task_dir / "task.json").is_file():
                    continue
                task = self.task(root, task_dir)
            except BudgetSpent:
                if self.loop and self.manifest:
                    self.manifest.record_cursor(task_dir.name)
                raise
            except OSError as error:   # one unreadable task never stops the run (review NB1)
                self.pending = []
                self.skipped_error.append({"task": task_dir.name, "error": error.__class__.__name__})
                if not self.loop:
                    self.errors.append({"task": task_dir.name, "error": error.__class__.__name__})
                continue
            if task:
                tasks.append(task)
        if self.loop and self.manifest:
            self.manifest.record_cursor(None)
        if not self.loop:
            self.linear_parents(tasks)
            self.lineage(root, tasks)
            self.records(root)
            self.journal(root)
            self.items(root)
            self.skills_records(root)
        self.flush()
        return self.receipt(len(tasks))

    def receipt(self, tasks):
        return {"tasks": tasks, "added": sum(self.added.values()), "existing": sum(self.existing.values()),
                "added_by_kind": dict(sorted(self.added.items())),
                "existing_by_kind": dict(sorted(self.existing.items())),
                "conflicts": self.conflicts, "errors": self.errors,
                "skipped_live": len(self.skipped_live), "changed_after_import": self.changed,
                "skipped_error": self.skipped_error, "already_imported": self.passed}


def skills_file(items):
    """The bytes of skills-records/<month>.jsonl: the month's SKR# items by key, one stored doc per line."""
    docs = {item["sk"]: item["doc"] for item in items}
    return "".join(docs[key] + "\n" for key in sorted(docs)).encode("utf-8")


def model_state_kinds():
    return {"CHK", "HOOK", "DIG"}


def item_events_by_id(events):
    by_item = {}
    for event in events:
        by_item.setdefault(event["item_id"], []).append(event)
    return by_item


# ---------------------------------------------------------------------------------------------------------
# The secretary's ledger (DESKSTACK_HOME/ledger.jsonl, plan section 4.5 step 4) into item events.

# The keys of a secretary row that are not item fields. A version 2 row (deskstack lib/deskstack/ledger.py ROW_KEYS)
# adds "record" and "seq". A version 1 row is read with the version 1 keys alone, so a version 1 ledger imports byte
# for byte as it did before version 2 rows were accepted.
SECRETARY_KEYS = ("v", "at", "op", "item_id")
SECRETARY_V2_KEYS = ("v", "record", "at", "op", "item_id", "seq")


def _secretary_keys(event):
    return SECRETARY_V2_KEYS if event["v"] == 2 else SECRETARY_KEYS


def _secretary_row(event):
    """True for a row deskstack's secretary writes: version 1 open, update or close, or version 2 (record "item", an
    integer seq) open, update, close or seen. A row's seq is not checked against its place: the secretary's reader
    (deskstack ledger.row_events) numbers an item's events by their order in the file, and so does this import."""
    if not isinstance(event, dict):
        return False
    if event.get("v") == 1:
        return event.get("op") in ("open", "update", "close")
    return (event.get("v") == 2 and event.get("record") == model.ITEM_RECORD and type(event.get("seq")) is int
            and event.get("op") in ("open", "update", "close", "seen"))


def _is_seen_mark(event):
    """A version 2 seen row, or an update whose only field is next_action none (the version 1 seen mark)."""
    if event["op"] == "seen":
        return True
    extra = {key for key in event if key not in _secretary_keys(event)}
    return event["op"] == "update" and extra == {"next_action"} and event["next_action"] == "none"


def secretary_fold(events):
    """deskstack ledger.fold, repeated here: the import's reference for what each item must project to."""
    items = {}
    for event in events:
        item_id, keys = event["item_id"], _secretary_keys(event)
        if event["op"] == "open":
            if item_id in items:
                continue
            item = {key: value for key, value in event.items() if key == "item_id" or key not in keys}
            item.update(opened_at=event["at"], updated_at=event["at"], closed=False)
            items[item_id] = item
            continue
        item = items.get(item_id)
        if item is not None and item["closed"] and _is_seen_mark(event):
            item["seen_folded"] = True
            continue
        if item is None or item["closed"] or event["op"] == "seen":
            continue
        for key, value in event.items():
            if key not in keys and key != "kind":
                item[key] = value
        item["updated_at"] = event["at"]
        if event["op"] == "close":
            item["closed"] = True
            item["closed_at"] = event["at"]
    return items


def secretary_item_events(lines):
    """(item events, lines skipped) for the lines of a secretary ledger.jsonl, in file order.

    open -> item-open, update -> item-update, close -> item-close, and the seen mark after a close (a version 2 seen
    row, or an update with only next_action none) -> item-seen. A line the fold ignores (a second open of an item, an
    event for an unknown item or after a close, a seen row for an open item) is skipped and counted. Raises Rejected
    for a line that is neither a v1 nor a v2 event (_secretary_row), and when the projections differ from
    secretary_fold in any item: nothing is imported then."""
    source, events, state, skipped = [], [], {}, 0
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except ValueError:
            raise model.Rejected(f"secretary ledger line {number} is not JSON") from None
        if not _secretary_row(event):
            raise model.Rejected(f"secretary ledger line {number} is not a v1 open, update or close event "
                                 "or a v2 item event")
        source.append(event)
        item_id, held = event.get("item_id"), state.get(event.get("item_id"))
        fields = {key: value for key, value in event.items() if key not in _secretary_keys(event)}
        if event["op"] == "open":
            if held is not None:
                skipped += 1
                continue
            kind = "item-open"
        elif held == "closed" and _is_seen_mark(event):
            kind, fields = "item-seen", {}
        elif held != "open" or event["op"] == "seen":
            skipped += 1
            continue
        else:
            fields.pop("kind", None)
            kind = "item-close" if event["op"] == "close" else "item-update"
        seq = sum(1 for row in events if row["item_id"] == item_id) + 1
        events.append(model.make_item_event(kind, item_id, seq, at=event["at"], fields=fields))
        state[item_id] = "closed" if kind in ("item-close", "item-seen") else "open"
    want, have = secretary_fold(source), model.project_items(events)
    if want != have:
        differ = sorted(item_id for item_id in set(want) | set(have) if want.get(item_id) != have.get(item_id))
        raise model.Rejected(f"secretary items project differently from the fold: {len(differ)} item(s)")
    return events, skipped


def import_secretary(path, store):
    """Append the secretary ledger at path to store (ledger_store.FileItemLog or sqlite_store.SqliteStore), which must
    hold no item yet. Returns {"items", "events", "skipped"}; the source file is only read."""
    lines = Path(path).read_text(encoding="utf-8").splitlines(keepends=True)
    events, skipped = secretary_item_events(lines)
    with store.lock():
        if store.item_events():
            raise model.Rejected("the target ledger already holds items; import the secretary ledger once")
        held = {}
        for event in events:
            store.append_item_event(event, held.get(event["item_id"], 0))
            held[event["item_id"]] = event["seq"]
    return {"items": len(held), "events": len(events), "skipped": skipped}


class ItemStoreTarget:
    """An ItemStore as a target of import_secretary: its transactions and HEAD conditions are the only lock."""

    def __init__(self, items):
        self.items = items

    def lock(self):
        import contextlib
        return contextlib.nullcontext()

    def item_events(self, item_id=None):
        import ledger_core
        return ledger_core.item_store_events(self.items, item_id)

    def append_item_event(self, event, expected_seq):
        import ledger_core
        ledger_core.item_store_append(self.items, event, expected_seq)


def open_item_target(spec):
    """The store a secretary import writes to: files:<ledger root> or sqlite:<path>."""
    import ledger_store
    if spec.startswith("files:"):
        return ledger_store.FileItemLog(ledger_store.FileStore(Path(spec[len("files:"):]).expanduser()))
    if spec.startswith("sqlite:"):
        return ItemStoreTarget(SqliteItemStore(spec[len("sqlite:"):]))
    raise SystemExit("--from secretary:<ledger.jsonl> goes with --to files:<ledger root> or sqlite:<path>")


def import_ledger(root, store, blob_dir=None):
    return Importer(store, blob_dir).run(root)


def open_store(spec):
    if not spec.startswith("sqlite:"):
        raise SystemExit("--to must be sqlite:<path> or remote:<config.json>")
    return SqliteItemStore(spec[len("sqlite:"):])


# ---------------------------------------------------------------------------------------------------------
# Role credentials live in aws_creds.py (design 11.1). The client side below imports it lazily, and these
# names stay reachable as ledger_import.<name> for existing callers, so the Lambda bundle (which vendors
# this file but not aws_creds.py) never imports it.

CREDENTIAL_NAMES = frozenset({"STS_VERSION", "REFRESH_MARGIN", "SESSION_SECONDS", "CredentialError", "Session",
                              "base_credentials", "assume_role", "RoleSession"})


def __getattr__(name):
    if name in CREDENTIAL_NAMES:
        import aws_creds
        return getattr(aws_creds, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---------------------------------------------------------------------------------------------------------
# Server side: the control function's `import` command (design 13, M5)

class Forbidden(Exception):
    """HTTP 403: the caller is not a cos-ledger-controller session."""


def handle_import(store, request, caller):
    """One `import` command: (status, body). Only a controller role session may import; every item is
    validated and scanned for secret shapes (design 9.5) before anything is written, and a rejected item
    is reported in its own result without stopping the others."""
    if not CONTROLLER_CALLER.fullmatch(caller or ""):
        return 403, {"error": "forbidden", "detail": "import needs a cos-ledger-controller session"}
    items = request.get("items") if isinstance(request, dict) else None
    if request.get("type") != "import" or not isinstance(items, list) or not 1 <= len(items) <= MAX_OPERATIONS:
        return 422, {"error": "rejected", "detail": f"an import carries 1 to {MAX_OPERATIONS} items"}
    guard = request.get("guard")
    if not valid_guard(guard):
        return 422, {"error": "rejected", "detail": "guard is {task, source_sha256}"}
    results, accepted, positions = [None] * len(items), [], []
    for index, item in enumerate(items):
        try:
            if not isinstance(item, dict):
                raise model.Rejected("an item is an object")
            validate_item(item)
            model.scan_secrets(item, "item")
        except model.Rejected as error:
            results[index] = {"status": "rejected", "reason": str(error)}
            continue
        accepted.append(item)
        positions.append(index)
    try:
        if not guard_holds(store, guard):
            return 200, {"results": [{"status": "changed"} for _item in items]}
        for index, result in zip(positions, import_items(store, accepted, guard) if accepted else []):
            results[index] = result
    except model.Unavailable as error:
        return 503, {"error": "unavailable", "kind": error.kind}
    return 200, {"results": results}


def function_url_event(store, event):
    """A Lambda function URL event (payload v2.0) for the control function's import route -> its response.
    The caller comes from requestContext.authorizer.iam (set by Lambda after SigV4), never from the body."""
    context = event.get("requestContext") or {}
    caller = ((context.get("authorizer") or {}).get("iam") or {}).get("userArn", "")
    method = (context.get("http") or {}).get("method", "")
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    if method != "POST":
        status, payload = 405, {"error": "method"}
    else:
        try:
            request = json.loads(body)
        except ValueError:
            request = None
        if not isinstance(request, dict):
            status, payload = 422, {"error": "rejected", "detail": "the body is a JSON object"}
        else:
            status, payload = handle_import(store, request, caller)
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(payload, ensure_ascii=False)}


# ---------------------------------------------------------------------------------------------------------
# Client side: remote mode

class BudgetSpent(Exception):
    """This run reached --max-requests or --deadline; the next run continues (keys are idempotent)."""


class Manifest:
    """Items the server is known to hold, by key and digest, so the loop resends only what changed.
    A key whose item differed on the server is remembered as a conflict with its digest, and a task the
    guard refused as changed with its source sha256, so each is reported without a request until the
    local file changes again.

    commit() appends what the last request taught to <path>.log (one JSON line per entry, fsynced), so a
    run killed at any point (TimeoutStartSec, shutdown, OOM) keeps every finished request (review B1).
    save() folds the log into <path> atomically and then empties the log; replaying a log over a base
    that already holds it is harmless."""

    def __init__(self, path, target):
        self.path, self.target = (Path(path) if path else None), target
        self.held, self.conflicts, self.changed, self.imported = {}, {}, {}, {}
        self.cursor = None
        self.unsaved = []
        if not self.path:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
            if isinstance(data, dict) and data.get("target") == target:
                parts = [data.get(name, {}) for name in ("held", "conflicts", "changed", "imported")]
                if all(isinstance(part, dict) for part in parts):
                    self.held, self.conflicts, self.changed, self.imported = parts
                    self.cursor = data.get("cursor") if isinstance(data.get("cursor"), str) else None
        except (ValueError, OSError):
            pass
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines() if self.log_path.is_file() else []
        except OSError:
            lines = []
        for line in lines:
            try:
                self._apply(json.loads(line))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue   # a torn last line from a killed run

    @property
    def log_path(self):
        return self.path.with_name(self.path.name + ".log")

    def _apply(self, entry):
        if entry["t"] != self.target:
            return
        if entry["s"] == "held":
            self.held[entry["k"]] = entry["d"]
            self.conflicts.pop(entry["k"], None)
        elif entry["s"] == "conflict":
            self.conflicts[entry["k"]] = {"digest": entry["d"], "held_by": entry.get("h")}
        elif entry["s"] == "changed":
            self.changed[entry["k"]] = entry["d"]
        elif entry["s"] == "imported":
            self.imported[entry["k"]] = entry["d"]
        elif entry["s"] == "cursor":
            self.cursor = entry["k"] if isinstance(entry["k"], str) else None

    def _note(self, entry):
        self._apply(entry)
        self.unsaved.append(entry)

    def done(self, task_id, source_sha):
        """"imported" or "changed" when the task was imported whole, or refused as changed, from these
        very task.json bytes; None otherwise."""
        if self.imported.get(task_id) == source_sha:
            return "imported"
        return "changed" if self.changed.get(task_id) == source_sha else None

    def record_imported(self, task_id, source_sha):
        self._note({"t": self.target, "s": "imported", "k": task_id, "d": source_sha})
        self.commit()

    def record_cursor(self, task_id):
        if task_id != self.cursor:
            self._note({"t": self.target, "s": "cursor", "k": task_id})

    def changed_task(self, guard):
        return bool(guard) and self.changed.get(guard["task"]) == guard["source_sha256"]

    def record_changed(self, guard):
        self._note({"t": self.target, "s": "changed", "k": guard["task"], "d": guard["source_sha256"]})

    def commit(self):
        if not self.path or not self.unsaved:
            self.unsaved = []
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.log_path, "a+", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            if stream.tell():   # end a torn line from a killed run, so this append stays readable (N-c)
                stream.seek(stream.tell() - 1)
                if stream.read(1) != "\n":
                    stream.write("\n")
            stream.write("".join(json.dumps(entry, separators=(",", ":")) + "\n" for entry in self.unsaved))
            stream.flush()
            os.fsync(stream.fileno())
        self.unsaved = []

    @staticmethod
    def key(item):
        return item["pk"] + "\t" + item["sk"]

    @staticmethod
    def digest(item):
        return hashlib.sha256(model.canonical(item).encode("utf-8")).hexdigest()[:32]

    def known(self, item):
        key, digest = self.key(item), self.digest(item)
        if self.held.get(key) == digest:
            return {"status": "existing", "same": True, "held_by": None}
        conflict = self.conflicts.get(key)
        if conflict and conflict.get("digest") == digest:
            return {"status": "existing", "same": False, "held_by": conflict.get("held_by")}
        return None

    def record(self, item, result):
        key, digest = self.key(item), self.digest(item)
        if result["status"] == "added" or (result["status"] == "existing" and result["same"]):
            self._note({"t": self.target, "s": "held", "k": key, "d": digest})
        elif result["status"] == "existing":
            self._note({"t": self.target, "s": "conflict", "k": key, "d": digest, "h": result.get("held_by")})

    def save(self):
        if not self.path:
            return
        self.commit()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".manifest-", dir=self.path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"schema": 3, "target": self.target, "held": self.held, "conflicts": self.conflicts,
                       "changed": self.changed, "imported": self.imported, "cursor": self.cursor},
                      stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)
        with open(self.log_path, "w", encoding="utf-8"):
            pass


class RemoteSink:
    """Sends items to the control function's `import` command, SigV4-signed with role credentials.

    credentials: an object with .credentials() -> sigv4.Credentials (RoleSession).
    Errors: Forbidden (403, the role may not import), model.Rejected (4xx), model.Unavailable after
    RETRIES retries of 429/5xx/network (or when the budget ends while retrying), BudgetSpent once
    max_requests requests were sent or `deadline` seconds have passed since the sink was made (keep it
    well under the unit's TimeoutStartSec, review B1)."""

    def __init__(self, url, credentials, *, region, manifest=None, max_requests=None, pace=0.0, deadline=None,
                 opener=urllib.request.urlopen, sleep=time.sleep, clock=time.monotonic):
        self.url, self.credentials, self.region = url, credentials, region
        self.manifest = manifest or Manifest(None, url)
        self.max_requests, self.pace, self.opener, self.sleep = max_requests, pace, opener, sleep
        self.deadline, self.clock, self.started = deadline, clock, clock()
        self.requests, self.sent, self.cached, self.added, self.withheld = 0, 0, 0, 0, 0

    def budget_left(self):
        if self.max_requests is not None and self.requests >= self.max_requests:
            return False
        return self.deadline is None or self.clock() - self.started < self.deadline

    def _post(self, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        kind = None
        for attempt in range(RETRIES + 1):
            if self.requests and self.pace:
                self.sleep(self.pace)
            if not self.budget_left():
                if kind:   # the service was failing: surface it rather than end the run quietly (review N3)
                    raise model.Unavailable(kind, "control function failing when the run budget ended")
                raise BudgetSpent(self.requests)
            headers = sigv4.sign("POST", self.url, {"Content-Type": "application/json"}, data,
                                 region=self.region, service="lambda", credentials=self.credentials.credentials())
            request = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
            self.requests += 1
            try:
                with self.opener(request, timeout=30) as response:
                    answer = json.loads(response.read() or b"{}")
                if isinstance(answer, dict):
                    return answer
                kind = "network"
            except urllib.error.HTTPError as error:
                try:
                    body = json.loads(error.read() or b"{}")
                except ValueError:
                    body = {}
                finally:
                    error.close()
                if error.code == 403:
                    raise Forbidden(body.get("detail") or body.get("Message") or "forbidden") from None
                if error.code == 503 and body.get("error") == "not_deployed":
                    raise model.Unavailable("unconfigured", "the control function is not deployed") from None
                if error.code not in {429, 500, 502, 503, 504}:
                    raise model.Rejected(f"HTTP {error.code}: {body.get('detail') or body.get('error') or ''}") from None
                kind = "throttled" if error.code == 429 or body.get("kind") == "throttled" else "network"
            except (urllib.error.URLError, OSError, socket.timeout, http.client.HTTPException, ValueError):
                kind = "network"
            if attempt < RETRIES:
                self.sleep(min(8.0, 2 ** attempt) * (0.5 + random_fraction()))
        raise model.Unavailable(kind, f"control function after {RETRIES} retries")

    def __call__(self, items, guard=None):
        if self.manifest.changed_task(guard):
            return [{"status": "changed"} for _item in items]
        results = [None] * len(items)
        outgoing = []
        for index, item in enumerate(items):
            known = self.manifest.known(item)
            if known is not None:
                results[index] = known
                self.cached += 1
                continue
            try:
                validate_item(item)
                model.scan_secrets(item, "item")   # a blocked value never leaves the host (design 9.5)
            except model.Rejected as error:
                results[index] = {"status": "rejected", "reason": str(error)}
                self.withheld += 1
                continue
            outgoing.append(index)
        position = 0
        for chunk in _chunks([items[index] for index in outgoing]):
            indexes = outgoing[position:position + len(chunk)]
            position += len(chunk)
            response = self._post({"type": "import", "items": chunk, **({"guard": guard} if guard else {})})
            answers = response.get("results")
            if not isinstance(answers, list) or len(answers) != len(chunk) or not all(
                    isinstance(answer, dict) and "status" in answer for answer in answers):
                raise model.Rejected("the import response does not answer every item")
            self.sent += len(chunk)
            if any(answer["status"] == "changed" for answer in answers):
                self.manifest.record_changed(guard)
                self.manifest.commit()
                return [{"status": "changed"} for _item in items]
            for index, item, result in zip(indexes, chunk, answers):
                results[index] = result
                self.manifest.record(item, result)
                self.added += result.get("status") == "added"
            self.manifest.commit()
        return results


def random_fraction():
    return int.from_bytes(os.urandom(2), "big") / 65535


def _ledger_store():
    """ledger_store.py beside this file, imported only on the client side: the Lambda bundle vendors this
    file without it, and its server path never reads a client config."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import ledger_store
    return ledger_store


def _site():
    """scripts/cos_site.py beside this file, imported only on the client side (the Lambda bundle has none)."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import cos_site
    return cos_site


def load_remote_config(path, hostname=None):
    """The cos-ledger-client config (design 4.4), checked to fail closed: a work boundary or a work host
    never reaches AWS, and the config passes the same boundary guard as ledger_store.open() and
    ledger_client.read_config (ledger_store.check_boundary: e.g. backend "sqlite" is for boundary work only)."""
    try:
        config = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise model.Unavailable("unconfigured", f"{path}: {error.__class__.__name__}") from None
    if not isinstance(config, dict) or config.get("boundary") != "personal":
        raise model.Unavailable("unconfigured", "remote import needs boundary personal")
    host = (hostname if hostname is not None else socket.gethostname().split(".")[0]).lower()
    site = _site()
    if site.boundary_of_this_host(host) != site.PERSONAL:
        raise model.Unavailable("unconfigured", f"host {host} never reaches the personal ledger "
                                f"({site.overlay_problem() or 'the work-host overlay lists it'})")
    store = _ledger_store()
    try:
        store.check_boundary(config, path)
    except store.ConfigError as error:
        raise model.Unavailable("unconfigured", str(error)) from None
    for field in ("region", "source_profile", "session_name"):
        if not isinstance(config.get(field), str) or not config[field]:
            raise model.Unavailable("unconfigured", f"config has no {field}")
    # The session name is the fleet user's own name: the deployed controller trust allows
    # RoleSessionName = ${aws:username} only (home-monitor cos-ledger.tf), so on the legacy host it is that host's
    # user name.
    urls, roles = config.get("urls"), config.get("roles")
    if not isinstance(urls, dict) or not isinstance(roles, dict) or not isinstance(urls.get("control"), str) \
            or not isinstance(roles.get("controller"), str):
        raise model.Unavailable("unconfigured", "config has no control URL or controller role")
    # Checked before any credential is fetched or any signed request leaves the host (review B3): the
    # region goes into the STS URL and the control URL receives the session token.
    region = config["region"]
    if not REGION.fullmatch(region):
        raise model.Unavailable("unconfigured", "config region is not an AWS region name")
    parts = urllib.parse.urlsplit(urls["control"])
    try:
        parts.port
    except ValueError:
        raise model.Unavailable("unconfigured", "control URL has a malformed port") from None
    host_pattern = FUNCTION_URL_HOST.replace("{region}", re.escape(region))
    if (parts.scheme != "https" or parts.username or parts.password or parts.port or parts.query
            or parts.fragment or parts.path not in ("", "/") or not re.fullmatch(host_pattern, parts.hostname or "")):
        raise model.Unavailable("unconfigured", "control URL is not an https Lambda function URL in the region")
    if not CONTROLLER_ROLE_ARN.fullmatch(roles["controller"]):
        raise model.Unavailable("unconfigured", "controller role is not cos-ledger-controller")
    return config


def remote_import(root, sink, *, ttl=None, loop=False, now=None, quiet_seconds=LOOP_QUIET_SECONDS):
    """Run the importer through a RemoteSink. Returns the receipt; complete is False when the run stopped
    at its request or time budget (the next run continues). loop=True selects the shadow loop's tasks
    (Importer). The manifest is committed after every request; save() only compacts it."""
    importer = Importer(None, None, sink=sink, ttl=ttl, loop=loop, now=now, quiet_seconds=quiet_seconds,
                        manifest=sink.manifest, stop=lambda: not sink.budget_left())
    complete = True
    try:
        receipt = importer.run(root)
    except BudgetSpent:
        complete = False
        receipt = importer.receipt(None)
    finally:
        sink.manifest.save()
    receipt.update({"complete": complete, "requests": sink.requests, "sent": sink.sent, "cached": sink.cached,
                    "withheld": sink.withheld, "server_added": sink.added})
    return receipt


def credential_error():
    import aws_creds
    return aws_creds.CredentialError


def open_remote(spec, args):
    config = load_remote_config(spec[len("remote:"):])
    state = Path(os.environ.get("COS_LEDGER_STATE") or "~/.local/state/cos-ledger").expanduser()
    import aws_creds
    session = aws_creds.RoleSession(config["source_profile"], config["roles"]["controller"], config["session_name"],
                                    region=config["region"], cache_path=state / "creds" / "import.json")
    manifest = Manifest(args.manifest or state / "import-manifest.json", config["urls"]["control"])
    return RemoteSink(config["urls"]["control"], session, region=config["region"], manifest=manifest,
                      max_requests=args.max_requests, pace=args.pace, deadline=args.deadline)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--from", dest="source", required=True)
    cli.add_argument("--to", required=True)
    cli.add_argument("--blobs")
    cli.add_argument("--receipt")
    cli.add_argument("--manifest", help="remote mode: items the server holds (default <state>/import-manifest.json)")
    cli.add_argument("--max-requests", type=int, default=None, help="remote mode: stop after this many requests")
    cli.add_argument("--pace", type=float, default=4.0,
                     help="remote mode: seconds between requests (100 items / 4 s = 25 writes/s, design 8.4)")
    cli.add_argument("--deadline", type=float, default=None,
                     help="remote mode: stop starting requests after this many seconds (under TimeoutStartSec)")
    cli.add_argument("--loop", action="store_true",
                     help="remote mode: the shadow loop: only quiescent terminal tasks, no shared mutable items")
    cli.add_argument("--ttl-seconds", type=int, default=None,
                     help="stamp ttl = now + N on every item (smoke namespace, design 4.6)")
    args = cli.parse_args(argv)
    ttl = int(time.time()) + args.ttl_seconds if args.ttl_seconds else None
    if args.source.startswith("secretary:"):
        if args.to.startswith("remote:"):
            cli.error("an item's text never leaves the host: --from secretary: imports into files: or sqlite: only")
        try:
            receipt = import_secretary(args.source[len("secretary:"):], open_item_target(args.to))
        except (model.Rejected, ValueError, OSError) as error:
            print(json.dumps({"error": error.__class__.__name__, "detail": str(error)}), file=sys.stderr)
            return 1
        print(json.dumps(receipt))
        return 0
    if args.to.startswith("remote:"):
        try:
            sink = open_remote(args.to, args)
            receipt = remote_import(Path(args.source), sink, ttl=ttl, loop=args.loop)
        except (model.Unavailable, model.Rejected, Forbidden, credential_error()) as error:
            print(json.dumps({"error": error.__class__.__name__, "detail": str(error)}), file=sys.stderr)
            return 2
    else:
        store = open_store(args.to)
        blob_dir = args.blobs or str(Path(args.to[len("sqlite:"):]).expanduser().parent / "blobs")
        receipt = Importer(store, blob_dir, ttl=ttl).run(Path(args.source))
    text = json.dumps(receipt, indent=2, ensure_ascii=False)
    if args.receipt:
        Path(args.receipt).write_text(text + "\n", encoding="utf-8")
    summary = {key: receipt[key] for key in ("tasks", "added", "existing")}
    summary |= {"conflicts": len(receipt["conflicts"]), "errors": len(receipt["errors"]),
                "skipped_live": receipt["skipped_live"], "changed_after_import": len(receipt["changed_after_import"]),
                "skipped_error": len(receipt["skipped_error"]), "already_imported": receipt["already_imported"]}
    summary |= {key: receipt[key] for key in ("complete", "requests", "sent", "cached", "server_added")
                if key in receipt}
    print(json.dumps(summary))
    return 0 if not receipt["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
