#!/usr/bin/env python3
"""The SQLite backend behind the ledger seam (ledger design sections 4.3-4.5 and 14, step M4w).

A work-boundary host keeps its ledger in one local SQLite file and never reaches the personal
AWS service. `ledger_store.open()` returns a SqliteStore when the client config
(~/.config/cos-ledger/config.json, rendered by the cos-ledger-client cookbook) reads

    {"schema": 1, "boundary": "work", "backend": "sqlite", "path": "~/.local/state/cos-ledger/ledger.sqlite3"}

and the opened root is the config's ledger root (`ledger_root`, default ledger_store.located_root(): the
deskstack ledger place, else the old chief-of-staff one).

Nothing here re-implements the kernel. Every task write is the kernel's `mirror` command
(ledger_core.plan_mirror) committed by LocalLedger over SqliteItemStore under BEGIN IMMEDIATE, so HEAD, the
event log, the owned indices, the pane and Linear sentinels and the feed stay exactly as an import or the
service would write them; reads replay the events (model.project). Inbox acknowledgements and journal lines
are LocalLedger.inbox_ack and LocalLedger.journal; named records are the REC# items ledger_import writes. So
`ledger_export.py --from sqlite:<path> --to files:<dir>` turns this store back into today's file layout
(rollback, C10), and `ledger_import.py --to sqlite:<path>` fills it from one.

The ledger lock and the watcher records stay host-local files under the ledger root (a FileStore over the same
root): they coordinate processes on this host and are not ledger data. Methods that hand out a file path into
a task directory (task_path, task_dir, lineage_dir and the other artifact paths) raise Unsupported: their
callers move to the kernel before a host flips to this backend.

The backend imports nothing that opens a network connection (socket, http.client, urllib.request, ssl); the
C13 check `sqlite_store.py doctor` reports the loaded modules, the boundary and any personal AWS field.

Usage: sqlite_store.py doctor [--config <client config>] [--root <ledger root>]
"""

import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

import ledger_model as model
from ledger_core import Command, LocalLedger, item_store_append, item_store_events
from ledger_model import Conflict, Rejected, Unavailable
from item_store import Always, Put, SqliteItemStore

SOURCE = "ledger-store"   # the kernel mirror's source (ledger_core.MIRROR_SOURCE): writes made through this seam
LEASE_HOLDER = "ledger-store"
# ledger_import.RECORDS and INBOX_ATTEMPT, repeated here so this backend does not import the importer (which
# carries the remote mode's HTTP client); test_ledger_sqlite_store checks that they stay equal.
RECORDS = {"linear-parents.json": "parents", "linear-projects.json": "projects"}
INBOX_ATTEMPT = re.compile(r"([0-9]+)-")
NETWORK_MODULES = ("socket", "ssl", "http.client", "urllib.request")
FILE_PATH_METHODS = ("task_path", "task_dir", "task_dirs", "entry_dir", "root_path", "read_root_text",
                     "replace_root_text", "has_artifact", "write_artifact_text", "lineage_dir")


class Unsupported(ValueError):
    """The sqlite backend has no file path to hand out for this call."""


def body_attrs(raw):
    """A file's bytes as item attributes (ledger_import.body_attrs): UTF-8 text or base64, plus sha256 and size."""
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


@contextlib.contextmanager
def kernel_errors():
    """The kernel's closed error set as the exceptions FileStore callers already handle: a refused or
    conflicting write is a ValueError with the kernel's text, an unavailable store an OSError."""
    try:
        yield
    except (Rejected, Conflict) as error:
        raise ValueError(str(error)) from None
    except Unavailable as error:
        raise OSError(f"ledger store unavailable: {error}") from None


def _file_path_method(name):
    def refuse(self, *_args, **_kwargs):
        raise Unsupported(f"the sqlite ledger backend has no file path for {name}(); this caller still needs "
                          f"the files backend")
    refuse.__name__ = name
    return refuse


class SqliteInbox:
    """One task's unread messages, read through the kernel at each call (FileStore's Inbox view)."""

    def __init__(self, store, task_id):
        self.store, self.task_id = store, task_id

    def names(self):
        return list(self.store._unread(self.task_id))

    def read(self, name, limit):
        """(bytes, None), or (None, reason) for an entry over limit bytes; FileNotFoundError when it is not
        (or no longer) unread."""
        item = self.store._unread(self.task_id).get(name)
        if item is None:
            raise FileNotFoundError(name)
        data = body_bytes(item[1])
        if len(data) > limit:
            return None, "exceeds %d KiB" % (limit // 1024)
        return data, None


class SqliteStore:
    """The ledger in one SQLite file, through LocalLedger(SqliteItemStore)."""

    backend = "sqlite"

    def __init__(self, path, runtime, *, clock=None):
        self.path = Path(path).expanduser()
        with kernel_errors():
            self.items = SqliteItemStore(self.path) if clock is None else SqliteItemStore(self.path, clock=clock)
        self.ledger = LocalLedger(self.items) if clock is None else LocalLedger(self.items, clock=clock)
        self.runtime = runtime          # FileStore over the ledger root: locks and watcher records only
        self.root = runtime.root

    def close(self):
        self.items.close()

    # --- locks and watchers: host-local files under the ledger root ------------------

    def lock(self):
        return self.runtime.lock()

    def lock_exists(self):
        return self.runtime.lock_exists()

    def shared_lock(self):
        return self.runtime.shared_lock()

    def try_prune_lock(self):
        return self.runtime.try_prune_lock()

    def watcher_path(self, name):
        return self.runtime.watcher_path(name)

    def read_watcher(self, name, default):
        return self.runtime.read_watcher(name, default)

    def read_watcher_bytes(self, name):
        return self.runtime.read_watcher_bytes(name)

    def write_watcher(self, name, data):
        self.runtime.write_watcher(name, data)

    def remove_watcher(self, name):
        self.runtime.remove_watcher(name)

    def append_watcher(self, name, line):
        self.runtime.append_watcher(name, line)

    # --- task records ----------------------------------------------------------------

    @staticmethod
    def _task_id(task_id):
        if not isinstance(task_id, str) or not model.TASK_ID.fullmatch(task_id):
            raise ValueError("invalid task ID")
        return task_id

    def read_task(self, task_id):
        """The task as tasks.py saved it (the replayed events); FileNotFoundError when the store lacks it."""
        self._task_id(task_id)
        try:
            return self.ledger.task(task_id)
        except Rejected:
            raise FileNotFoundError(f"no task {task_id} in {self.path}") from None

    def save_task(self, task):
        """Commit the whole task as the kernel's mirror command: the change from the stored task (or the
        snapshot of a new one), under the stored HEAD seq and owner."""
        task_id = self._task_id(task.get("id"))
        task = json.loads(json.dumps(task))
        head = self.items.get(*model.head_key(task_id))
        before = self.ledger.task(task_id) if head is not None else None
        after_sha = model.task_digest(task)
        if before is not None and model.task_digest(before) == after_sha:
            return
        common = {"source": SOURCE, "before_sha256": model.task_digest(before) if before is not None else None,
                  "after_sha256": after_sha}
        payload = {**common, "snapshot": task}
        if before is not None:
            try:
                changes, history = model.mirror_changes(before, task)
                payload = {**common, "event": {"at": task.get("updated_at") or "", "changes": changes,
                                               "history": history}}
            except Rejected:   # e.g. a rewritten history: the kernel judges the whole task
                pass
        actor = (before if before is not None else task).get("owner") or ""
        command = Command("mirror", task_id, "store-" + uuid.uuid4().hex, actor, None,
                          head["seq"] if head is not None else None, payload)
        with kernel_errors():
            self.ledger.submit(command)

    def task_names(self):
        """Every task id the store holds, sorted (the task entries of FileStore's listing)."""
        return sorted(item["task"] for item in self.items.query("IDX#TASK"))

    def iter_tasks(self, encoding=None, skip_unreadable=False, ordered=True):
        """Every task in id order; with skip_unreadable, a task whose events cannot be replayed is left out."""
        for task_id in self.task_names():
            if not skip_unreadable:
                yield self.read_task(task_id)
                continue
            try:
                task = self.read_task(task_id)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            yield task

    def has_task(self, name):
        return bool(model.TASK_ID.fullmatch(name or "")) and self.items.get(*model.head_key(name)) is not None

    def read_task_bytes(self, name):
        """task.json's bytes as FileStore would hold them (model.render_task)."""
        return model.render_task(self.read_task(name))

    def read_task_text(self, name, encoding=None):
        return self.read_task_bytes(name).decode("utf-8")

    # --- items (unified ledger, plan section 4.2) -------------------------------------------

    def item_events(self, item_id=None):
        """Every item event in the order it was appended, or one item's in seq order (ledger_core.item_store_events)."""
        with kernel_errors():
            return item_store_events(self.items, item_id)

    def append_item_event(self, event, expected_seq):
        """One item event under the item's HEAD seq condition (ledger_core.item_store_append); ValueError otherwise."""
        with kernel_errors():
            item_store_append(self.items, event, expected_seq)

    # --- skills records -----------------------------------------------------------------

    def skills_record(self, controller, record):
        """Store one received attempt's skills record (LocalLedger.skills_record); ValueError when it is refused."""
        with kernel_errors():
            return self.ledger.skills_record(controller, record)

    def skills_records(self, month, after=None, limit=model.SKILLS_PAGE_DEFAULT):
        """One page of a month's skills records (LocalLedger.skills_records)."""
        with kernel_errors():
            return self.ledger.skills_records(month, after, limit)

    # --- named records ------------------------------------------------------------------

    @staticmethod
    def _record_key(name):
        if name not in RECORDS:
            raise Unsupported(f"the sqlite ledger backend keeps the records {', '.join(sorted(RECORDS))}, "
                              f"not {name!r}")
        return model.record_key(RECORDS[name])

    def read_records(self, name):
        item = self.items.get(*self._record_key(name))
        return json.loads(body_bytes(item)) if item is not None else {}

    def save_records(self, name, records):
        """The file's bytes (indent 2, ensure_ascii off, newline) as the REC# item ledger_import writes."""
        key = self._record_key(name)
        raw = (json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with kernel_errors():
            self.items.transact([Put({"pk": key[0], "sk": key[1], **body_attrs(raw)}, Always())])

    # --- journal -------------------------------------------------------------------------

    def append_journal(self, day, entry):
        """Append one "- HH:MM text\\n" entry to the day (`YYYY-MM-DD.md`); returns where it went.

        Lines read back in key order (N#<epoch ms>#<id>), so the key's millisecond is never below the day's
        last line's + 1: two appends in one millisecond (or after a clock step back) keep insertion order,
        which the kernel's own key (now ms, then a random id) does not."""
        stem = day[:-3] if day.endswith(".md") else day
        now_ms = int(self.ledger.clock() * 1000)
        last = self.items.query(model.journal_pk(stem), prefix="N#", limit=1, reverse=True)
        if last:
            now_ms = max(now_ms, int(last[0]["sk"][2:15]) + 1)
        with kernel_errors():
            self.ledger.journal(stem, entry[:-1] if entry.endswith("\n") else entry,
                                key=f"{now_ms:013d}#{self.ledger.new_id()}")
        return f"{self.path}#journal/{stem}.md"

    # --- inbox ------------------------------------------------------------------------------

    def _partitions(self, task_id):
        head = self.items.get(*model.head_key(task_id)) or {}
        numbers = {item["attempt"] for item in self.items.query("T#" + task_id, prefix="WP#")}
        numbers.update(range(1, int(head.get("attempts_n") or 0) + 1))
        return sorted(numbers)

    def _messages(self, task_id):
        """name -> (attempt, item) for every message, read or not."""
        found = {}
        for number in self._partitions(task_id):
            for item in self.ledger.facts(task_id, number, "MSG#"):
                found[item["sk"][4:]] = (number, item)
        return found

    def _unread(self, task_id):
        found = {}
        for number in self._partitions(task_id):
            for item in self.ledger.inbox(task_id, number):
                found[item["sk"][4:]] = (number, item)
        return dict(sorted(found.items()))

    @contextlib.contextmanager
    def inbox(self, name):
        """The task's unread inbox, or None when the task has no messages at all."""
        if not model.TASK_ID.fullmatch(name or "") or not self._messages(name):
            yield None
        else:
            yield SqliteInbox(self, name)

    def inbox_names(self, name):
        return list(self._unread(self._task_id(name)))

    def read_inbox_file(self, name, entry, limit):
        """At most limit + 1 bytes of one unread entry; None when there is no such entry."""
        item = self._unread(self._task_id(name)).get(entry)
        return None if item is None else body_bytes(item[1])[:limit + 1]

    def ack_inbox(self, name, entry):
        """Mark one unread entry read (LocalLedger.inbox_ack under the task owner's lease)."""
        self._task_id(name)
        if not self._messages(name):
            raise ValueError("the task has no inbox")
        unread = self._unread(name)
        if entry not in unread:
            raise ValueError("no such unread inbox entry")
        number = unread[entry][0]
        head = self.items.get(*model.head_key(name))
        if head is None:
            raise ValueError("the task has no inbox")
        owner = head["owner"]
        with kernel_errors():
            lease = self.items.get(*model.lease_key(owner))
            epoch = lease["epoch"] if lease is not None else self.ledger.claim_lease(owner, LEASE_HOLDER)
            self.ledger.inbox_ack(owner, epoch, name, number, entry)


for _name in FILE_PATH_METHODS:
    setattr(SqliteStore, _name, _file_path_method(_name))


# ---------------------------------------------------------------------------------------------------------
# doctor (C13)

def network_modules():
    return sorted(name for name in NETWORK_MODULES if name in sys.modules)


def doctor(config_file=None, root=None, state=None):
    """The C13 boundary report of a work host: the client config's backend and boundary, any personal AWS
    field, a creds/ directory under the client state, the store's integrity and the network modules loaded
    after opening it. ok is true only for backend sqlite, boundary work and nothing personal-AWS anywhere."""
    import ledger_store
    path = Path(config_file or os.environ.get(ledger_store.CLIENT_CONFIG_ENV) or ledger_store.DEFAULT_CLIENT_CONFIG).expanduser()
    state = Path(state or os.environ.get("COS_LEDGER_STATE") or "~/.local/state/cos-ledger").expanduser()
    report = {"config": str(path), "state": str(state), "creds_dir": (state / "creds").exists()}
    try:
        raw = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        report.update(ok=False, error=f"client config unreadable: {type(error).__name__}")
        return report
    if not isinstance(raw, dict):
        report.update(ok=False, error="client config is not a JSON object")
        return report
    report.update(backend=raw.get("backend", "files"), boundary=raw.get("boundary"),
                  aws_fields=ledger_store.aws_fields(raw))
    try:
        store = ledger_store.open(Path(root).expanduser() if root else None, client_config=path)
    except (ValueError, OSError) as error:
        report.update(ok=False, error=str(error))
        return report
    if getattr(store, "backend", "files") == "sqlite":   # also when this file runs as __main__
        report["path"] = str(store.path)
        report["integrity"] = store.items.connection.execute("PRAGMA integrity_check").fetchone()[0]
        report["tasks"] = len(store.task_names())
        store.close()
    report["store"] = type(store).__name__
    report["network_modules"] = network_modules()
    report["ok"] = (report["backend"] == "sqlite" and report["boundary"] == "work" and not report["aws_fields"]
                    and not report["creds_dir"] and report.get("integrity") == "ok" and not report["network_modules"])
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = cli.add_subparsers(dest="command", required=True)
    check = sub.add_parser("doctor", help="C13: report the backend, the boundary and any personal AWS field")
    check.add_argument("--config")
    check.add_argument("--root")
    check.add_argument("--state")
    args = cli.parse_args(argv)
    report = doctor(args.config, args.root, args.state)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
