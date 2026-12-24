#!/usr/bin/env python3
"""Item records of the unified ledger (plan sections 4.2, 4.5 and 4.6).

The secretary's items live beside the tasks: <root>/items/events.jsonl on the files backend, ITEM# items on an
ItemStore. These tests drive them through ledger_core.ItemLedger, ledger_import, ledger_export and the client's
item mirror, and compare what a caller can read back with what the plan requires. Every value is Sample Co. data.
"""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client  # noqa: E402
import ledger_conservation  # noqa: E402
import ledger_core  # noqa: E402
import ledger_export  # noqa: E402
import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_store  # noqa: E402
import sqlite_store  # noqa: E402
from item_store import SqliteItemStore  # noqa: E402
import test_site  # noqa: E402

test_site.use_fixture_site()

JST = timezone(timedelta(hours=9))
START = datetime(2027, 1, 12, 10, 0, tzinfo=JST)
# Plan section 4.6 (M1): what a host that sets "items": "metadata" sends of an item, all of these and nothing else.
METADATA_KEYS = ["record", "item_id", "op", "at", "kind", "state", "next_action", "due", "since", "seen_at",
                 "close_reason", "task_id", "decider_is_self", "options_count", "checklist_counts", "source_kind",
                 "links_count"]
# Text an item holds that must stay on the host (plan section 4.6).
PRIVATE_TEXT = ("Sample Co. quarterly report", "p-sample-buyer", "https://sample.example/mail/1",
                "sample checklist step", "sample-thread-7", "Option A at Sample Co.")
OPTIONS = [{"key": "A", "label": "Option A at Sample Co.", "cost": "one day", "recommended": True},
           {"key": "B", "label": "Option B", "cost": "two days"},
           {"key": "keep", "label": "Keep as is", "cost": "none"}]
TASK = "0123456789abcdef"


def ticking_clock(start=START):
    state = {"minutes": 0}

    def clock():
        state["minutes"] += 1
        return start + timedelta(minutes=state["minutes"])
    return clock


def private_dir(parent, name):
    path = Path(parent) / name
    path.mkdir(mode=0o700)
    return path


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cos-items-"))
        os.chmod(self.dir, 0o700)
        self.addCleanup(shutil.rmtree, self.dir, True)
        patcher = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.dir / "no-client-config.json"),
                                               "COS_LEDGER_STATE": str(self.dir / "client-state")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def files_store(self, name="root"):
        return ledger_store.FileItemLog(ledger_store.FileStore(self.dir / name))

    def sqlite_store(self, name="db"):
        store = sqlite_store.SqliteStore(private_dir(self.dir, name) / "ledger.sqlite3",
                                         ledger_store.FileStore(self.dir / (name + "-runtime")))
        self.addCleanup(store.close)
        return store

    def ledger(self, store, **options):
        return ledger_core.ItemLedger(store, clock=ticking_clock(), rng=random.Random(5), **options)


def script(ledger):
    """One of each write: two items, an update, a close, a seen mark, and an item linked to a task."""
    report = ledger.open("commitment", "Sample Co. quarterly report", due="2027-01-15T18:00:00+09:00",
                         source={"kind": "conversation", "ref": "sample-thread-7"})["item_id"]
    reply = ledger.open("awaiting_reply", "Sample Co. reply", counterpart="p-sample-buyer",
                        links=["https://sample.example/mail/1"])["item_id"]
    ledger.update(report, state="doing", checklist=[{"text": "sample checklist step", "state": "done"},
                                                    {"text": "second step", "state": "todo"}])
    ledger.close(report, "completed", result_link="https://sample.example/r/1")
    ledger.seen(report)
    ledger.update(reply, task_id=TASK, seen_at="2027-01-12T10:30:00+09:00")
    return report, reply


class LifecycleTests(Scratch):
    def check_lifecycle(self, store):
        ledger = self.ledger(store)
        report, reply = script(ledger)
        items = ledger.items()
        self.assertEqual(list(items), [report, reply])
        self.assertEqual(items[report], {
            "item_id": report, "kind": "commitment", "title": "Sample Co. quarterly report", "state": "done",
            "due": "2027-01-15T18:00:00+09:00", "since": "2027-01-12T10:01:00+09:00",
            "source": {"kind": "conversation", "ref": "sample-thread-7"},
            "opened_at": "2027-01-12T10:01:00+09:00", "updated_at": "2027-01-12T10:04:00+09:00", "closed": True,
            "checklist": [{"text": "sample checklist step", "state": "done"}, {"text": "second step", "state": "todo"}],
            "close_reason": "completed", "result_link": "https://sample.example/r/1",
            "closed_at": "2027-01-12T10:04:00+09:00", "seen_folded": True})
        self.assertEqual(items[reply]["state"], "waiting")
        self.assertEqual(items[reply]["task_id"], TASK)
        self.assertFalse(items[reply]["closed"])
        self.assertEqual([e["type"] for e in ledger.events(report)],
                         ["item-open", "item-update", "item-close", "item-seen"])

    def test_items_open_update_close_and_seen_on_files(self):
        self.check_lifecycle(self.files_store())

    def test_items_open_update_close_and_seen_on_sqlite(self):
        self.check_lifecycle(self.sqlite_store())

    def test_files_and_sqlite_hold_the_same_events_and_projections(self):
        files, sqlite = self.ledger(self.files_store()), self.ledger(self.sqlite_store())
        script(files)
        script(sqlite)
        self.assertEqual(files.events(), sqlite.events())
        self.assertEqual(json.dumps(files.items()), json.dumps(sqlite.items()))   # key order too

    def test_refused_writes_leave_the_log_unchanged(self):
        for store in (self.files_store(), self.sqlite_store()):
            ledger = self.ledger(store)
            report, _reply = script(ledger)
            before = ledger.events()
            cases = [
                (model.ClosedItem, lambda: ledger.update(report, state="todo")),
                (model.ClosedItem, lambda: ledger.close(report, "completed")),
                (model.UnknownItem, lambda: ledger.update("it-20270112-ffff", state="doing")),
                (model.UnknownItem, lambda: ledger.seen("it-20270112-ffff")),
                (model.ItemRejected, lambda: ledger.update(report, kind="tracking")),
                (model.ItemRejected, lambda: ledger.close(_reply, "completed", state="waiting")),
                (model.ItemRejected, lambda: ledger.open("commitment", "x" * 121)),
                (model.ItemRejected, lambda: ledger.open("commitment", "ok", counterpart="Sample Person")),
            ]
            for error, write in cases:
                with self.subTest(store=type(store).__name__, error=error.__name__):
                    with self.assertRaises(error):
                        write()
                    self.assertEqual(ledger.events(), before)

    def test_seen_is_only_for_a_closed_item(self):
        ledger = self.ledger(self.files_store())
        item = ledger.open("tracking", "Sample Co. watch")["item_id"]
        with self.assertRaises(model.ItemRejected):
            ledger.seen(item)
        self.assertNotIn("seen_folded", ledger.item(item))

    def test_an_item_cannot_be_opened_twice(self):
        ledger = self.ledger(self.files_store())
        item = ledger.open("tracking", "Sample Co. watch")["item_id"]
        with self.assertRaises(model.ItemRejected):
            ledger.open("tracking", "again", item_id=item)
        self.assertEqual(len(ledger.events(item)), 1)

    def test_the_secretary_defaults_apply_on_open(self):
        ledger = self.ledger(self.files_store())
        decision = ledger.open("decision_pending", "Sample Co. venue", decider="p-self", options=OPTIONS)
        self.assertEqual((decision["state"], decision["next_action"], decision["since"]),
                         ("needs-user", "choose", decision["opened_at"]))
        self.assertRegex(decision["item_id"], r"^it-20270112-[0-9a-f]{4}$")


class GateTests(Scratch):
    def test_gt20_a_decision_needs_valid_options_and_a_decider(self):
        ledger = self.ledger(self.files_store())
        bad = [{"key": "A", "label": "only", "cost": "x", "recommended": True},
               {"key": "B", "label": "two", "cost": "y"}, {"key": "C", "label": "three", "cost": "z"}]
        with self.assertRaises(model.ItemRejected) as caught:
            ledger.open("decision_pending", "Sample Co. venue", decider="p-self", options=bad)
        self.assertEqual(caught.exception.gate, "GT20")
        with self.assertRaises(model.ItemRejected) as caught:
            ledger.open("decision_pending", "Sample Co. venue", options=OPTIONS)
        self.assertEqual(caught.exception.gate, "GT20")
        self.assertEqual(ledger.events(), [])

    def test_gt26_a_decision_is_never_put_to_the_owner_for_someone_else(self):
        ledger = self.ledger(self.files_store())
        with self.assertRaises(model.ItemRejected) as caught:
            ledger.open("decision_pending", "Sample Co. venue", decider="p-sample-buyer", options=OPTIONS)
        self.assertEqual(caught.exception.gate, "GT26")
        item = ledger.open("decision_pending", "Sample Co. venue", decider="p-self", options=OPTIONS)["item_id"]
        with self.assertRaises(model.ItemRejected) as caught:
            ledger.update(item, decider="p-sample-buyer")
        self.assertEqual(caught.exception.gate, "GT26")
        self.assertEqual(ledger.item(item)["decider"], "p-self")


class FilesLogTests(Scratch):
    def test_the_log_is_one_validated_line_per_event_and_only_grows(self):
        store = self.files_store()
        ledger = self.ledger(store)
        first = ledger.open("tracking", "Sample Co. watch")["item_id"]
        log = self.dir / "root" / "items" / "events.jsonl"
        head = log.read_bytes()
        ledger.update(first, state="doing")
        self.assertTrue(log.read_bytes().startswith(head))
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["type"] for line in lines], ["item-open", "item-update"])
        self.assertEqual(oct(log.stat().st_mode & 0o777), "0o600")

    def test_a_torn_last_line_is_refused_not_read_past(self):
        # A whole event without its newline: read as a line, the next append would run into it.
        store = self.files_store()
        self.ledger(store).open("tracking", "Sample Co. watch")
        log = self.dir / "root" / "items" / "events.jsonl"
        torn = model.make_item_event("item-open", "it-20270112-0aaa", 1, at="2027-01-12T11:00:00+09:00",
                                     fields={"kind": "tracking", "title": "torn"})
        with log.open("ab") as stream:
            stream.write(model.event_doc(torn).encode("utf-8"))
        held = log.read_bytes()
        with self.assertRaises(ValueError):
            store.item_events()
        with self.assertRaises(ValueError):
            self.ledger(store).open("tracking", "another")
        self.assertEqual(log.read_bytes(), held)


    def test_a_read_during_an_append_waits_for_the_whole_line(self):
        store = self.files_store()
        item = self.ledger(store).open("tracking", "Sample Co. watch")["item_id"]
        real_write, seen = os.write, []

        def read():
            try:
                seen.append(len(self.files_store().item_events()))
            except ValueError as error:
                seen.append(error)

        reader = threading.Thread(target=read)

        def in_two_steps(descriptor, data):
            if reader.ident is not None or not data.endswith(b"}\n"):
                return real_write(descriptor, data)
            half = real_write(descriptor, data[:len(data) // 2])
            reader.start()
            reader.join(timeout=0.5)   # a reader that waits for this writer is still there afterwards
            return half + real_write(descriptor, data[half:])

        with mock.patch.object(os, "write", in_two_steps):
            self.ledger(store).update(item, state="doing")
        reader.join(timeout=30)
        self.assertEqual(seen, [2])


class StaleWriterTests(Scratch):
    def test_a_stale_writer_cannot_append_past_the_item(self):
        for store in (self.files_store(), self.sqlite_store()):
            with self.subTest(store=type(store).__name__):
                ledger = self.ledger(store)
                item = ledger.open("tracking", "Sample Co. watch")["item_id"]
                stale = model.make_item_event("item-update", item, 2, at="2027-01-12T11:00:00+09:00",
                                              fields={"state": "doing"})
                ledger.update(item, state="waiting")
                with store.lock(), self.assertRaises(ValueError):
                    store.append_item_event(stale, 1)
                self.assertEqual(ledger.item(item)["state"], "waiting")
                self.assertEqual([event["seq"] for event in ledger.events(item)], [1, 2])

    def test_tasks_never_see_the_items_directory(self):
        store = self.files_store()
        self.ledger(store).open("tracking", "Sample Co. watch")
        self.assertEqual(list(store.store.iter_tasks()), [])
        self.assertNotIn("items", ledger_store.task_dir_names(store.root))


class RoundTripTests(Scratch):
    def test_files_to_sqlite_to_files_is_byte_identical(self):
        script(self.ledger(self.files_store()))
        target = SqliteItemStore(private_dir(self.dir, "imported") / "ledger.sqlite3")
        self.addCleanup(target.close)
        receipt = ledger_import.import_ledger(self.dir / "root", target)
        self.assertEqual(receipt["errors"], [])
        ledger_export.export_ledger(target, self.dir / "exported")
        self.assertEqual((self.dir / "exported/items/events.jsonl").read_bytes(),
                         (self.dir / "root/items/events.jsonl").read_bytes())
        again = ledger_import.import_ledger(self.dir / "root", target)
        self.assertEqual((again["added"], again["conflicts"]), (0, []))

    def test_sqlite_export_then_import_round_trips_exactly(self):
        source = self.sqlite_store("source")
        script(self.ledger(source))
        ledger_export.export_ledger(source.items, self.dir / "exported")
        target = self.sqlite_store("target")
        ledger_import.import_ledger(self.dir / "exported", target.items)
        self.assertEqual(target.item_events(), source.item_events())
        self.assertEqual(json.dumps(self.ledger(target).items()), json.dumps(self.ledger(source).items()))

    def test_c14_holds_for_an_import_and_fails_when_an_item_event_is_lost(self):
        script(self.ledger(self.files_store()))
        path = private_dir(self.dir, "imported") / "ledger.sqlite3"
        target = SqliteItemStore(path)
        self.addCleanup(target.close)
        ledger_import.import_ledger(self.dir / "root", target)
        verdict = ledger_conservation.c14_items(self.dir / "root", target)
        self.assertTrue(verdict["pass"], verdict)
        self.assertEqual((verdict["items"], verdict["events"]), (2, 6))
        lost = ledger_conservation.copy_store(path, self.dir / "imported" / "lost.sqlite3")
        self.addCleanup(lost.close)
        pk, sk = ledger_conservation.first_item(lost, "ITEM#%|EV#%")
        ledger_conservation.delete_item(lost, pk, sk)
        self.assertFalse(ledger_conservation.c14_items(self.dir / "root", lost)["pass"])

    def test_run_all_carries_c14_when_the_ledger_holds_items(self):
        # A ledger without items reports C1-C10 only (test_ledger_sqlite_store); one with items adds C14.
        script(self.ledger(self.files_store()))
        ledger_conservation.freeze(self.dir / "root", self.dir / "frozen")
        target = SqliteItemStore(private_dir(self.dir, "imported") / "ledger.sqlite3")
        self.addCleanup(target.close)
        ledger_import.import_ledger(self.dir / "frozen", target)
        report = ledger_conservation.run_all(self.dir / "frozen", target, private_dir(self.dir, "blobs"),
                                             self.dir / "runs")
        checks = {check["check"]: check for check in report["checks"]}
        self.assertTrue(checks["C14 items"]["pass"], checks["C14 items"])
        self.assertEqual(checks["C14 items"]["events"], 6)

    def test_the_remote_import_never_sends_an_item(self):
        script(self.ledger(self.files_store()))
        sent = []

        def sink(items, guard=None):
            sent.extend(items)
            return [{"status": "added"} for _item in items]
        ledger_import.Importer(None, None, sink=sink).run(self.dir / "root")
        self.assertEqual([item for item in sent if item["pk"].startswith(("ITEM#", "IDX#ITEM"))], [])
        local = []
        ledger_import.Importer((), None, sink=lambda items, guard=None: local.extend(items) or
                               [{"status": "added"} for _item in items]).run(self.dir / "root")
        self.assertTrue(any(item["pk"].startswith("ITEM#") for item in local))   # positive control

    def test_freeze_keeps_the_item_log(self):
        script(self.ledger(self.files_store()))
        ledger_conservation.freeze(self.dir / "root", self.dir / "frozen")
        self.assertEqual((self.dir / "frozen/items/events.jsonl").read_bytes(),
                         (self.dir / "root/items/events.jsonl").read_bytes())


SECRETARY_LINES = [
    {"v": 1, "at": "2027-01-10T09:00:00+09:00", "op": "open", "item_id": "it-20270110-00a1", "kind": "commitment",
     "title": "Sample Co. draft", "state": "todo", "since": "2027-01-10T09:00:00+09:00"},
    {"v": 1, "at": "2027-01-10T09:05:00+09:00", "op": "open", "item_id": "it-20270110-00b2", "kind": "awaiting_reply",
     "title": "Sample Co. answer", "state": "waiting", "counterpart": "p-sample-buyer", "next_action": "none",
     "since": "2027-01-10T09:05:00+09:00"},
    {"v": 1, "at": "2027-01-10T10:00:00+09:00", "op": "update", "item_id": "it-20270110-00a1", "state": "doing"},
    {"v": 1, "at": "2027-01-10T11:00:00+09:00", "op": "close", "item_id": "it-20270110-00a1", "state": "done",
     "close_reason": "completed"},
    {"v": 1, "at": "2027-01-10T11:30:00+09:00", "op": "update", "item_id": "it-20270110-00a1", "next_action": "none"},
    {"v": 1, "at": "2027-01-10T12:00:00+09:00", "op": "update", "item_id": "it-20270110-00a1", "state": "todo"},
    {"v": 1, "at": "2027-01-10T12:30:00+09:00", "op": "update", "item_id": "it-20270110-0fff", "state": "todo"},
]


def v2(at, op, item_id, seq, **fields):
    """A row as deskstack's secretary writes it since version 2 (lib/deskstack/ledger.py _row)."""
    return {"v": 2, "record": "item", "at": f"2027-01-11T{at}:00+09:00", "op": op, "item_id": item_id, "seq": seq,
            **fields}


INVOICE, REPLY = "it-20270111-00c3", "it-20270111-00d4"
# open, update, close and seen as the secretary writes them, plus a seen row for an open item, which the secretary's
# reader (ledger.row_events) skips.
SECRETARY_V2_LINES = [
    v2("09:00", "open", INVOICE, 1, kind="commitment", title="Sample Co. invoice", state="todo",
       since="2027-01-11T09:00:00+09:00"),
    v2("09:05", "open", REPLY, 1, kind="draft_pending", title="Sample Co. reply", state="needs-user",
       next_action="approve", links=["draft:dr-20270111-0a0b"], since="2027-01-11T09:05:00+09:00"),
    v2("10:00", "update", INVOICE, 2, state="doing", due="2027-01-15T18:00:00+09:00"),
    v2("10:30", "seen", REPLY, 2),
    v2("11:00", "close", INVOICE, 3, state="done", close_reason="completed"),
    v2("11:30", "seen", INVOICE, 4),
]
# What the secretary reads from SECRETARY_V2_LINES (contracts/board.md "Item records"): no row key becomes a field.
SECRETARY_V2_ITEMS = {
    INVOICE: {"item_id": INVOICE, "kind": "commitment", "title": "Sample Co. invoice", "state": "done",
              "since": "2027-01-11T09:00:00+09:00", "due": "2027-01-15T18:00:00+09:00",
              "opened_at": "2027-01-11T09:00:00+09:00", "updated_at": "2027-01-11T11:00:00+09:00", "closed": True,
              "close_reason": "completed", "closed_at": "2027-01-11T11:00:00+09:00", "seen_folded": True},
    REPLY: {"item_id": REPLY, "kind": "draft_pending", "title": "Sample Co. reply", "state": "needs-user",
            "next_action": "approve", "links": ["draft:dr-20270111-0a0b"], "since": "2027-01-11T09:05:00+09:00",
            "opened_at": "2027-01-11T09:05:00+09:00", "updated_at": "2027-01-11T09:05:00+09:00", "closed": False},
}


class SecretaryImportTests(Scratch):
    def write_secretary(self, lines=SECRETARY_LINES):
        path = self.dir / "ledger.jsonl"
        path.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
        return path

    def test_the_secretary_ledger_projects_as_its_fold(self):
        source = self.write_secretary()
        for spec in ("files:%s" % (self.dir / "root"), "sqlite:%s" % (private_dir(self.dir, "db") / "l.sqlite3")):
            with self.subTest(spec=spec.split(":")[0]):
                target = ledger_import.open_item_target(spec)
                receipt = ledger_import.import_secretary(source, target)
                self.assertEqual(receipt, {"items": 2, "events": 5, "skipped": 2})
                items = model.project_items(target.item_events())
                self.assertEqual(items["it-20270110-00a1"], {
                    "item_id": "it-20270110-00a1", "kind": "commitment", "title": "Sample Co. draft", "state": "done",
                    "since": "2027-01-10T09:00:00+09:00", "opened_at": "2027-01-10T09:00:00+09:00",
                    "updated_at": "2027-01-10T11:00:00+09:00", "closed": True, "close_reason": "completed",
                    "closed_at": "2027-01-10T11:00:00+09:00", "seen_folded": True})
                self.assertEqual(items["it-20270110-00b2"]["counterpart"], "p-sample-buyer")
                with self.assertRaises(model.Rejected):
                    ledger_import.import_secretary(source, target)   # once only

    def test_the_cli_imports_and_never_sends_the_secretary_ledger_anywhere(self):
        source = self.write_secretary()
        run = subprocess.run([sys.executable, str(HERE / "ledger_import.py"), "--from", f"secretary:{source}",
                              "--to", f"files:{self.dir / 'root'}"], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["items"], 2)
        refused = subprocess.run([sys.executable, str(HERE / "ledger_import.py"), "--from", f"secretary:{source}",
                                  "--to", f"remote:{self.dir / 'config.json'}"], capture_output=True, text=True,
                                 timeout=60)
        self.assertNotEqual(refused.returncode, 0)

    def targets(self):
        """A fresh, empty files: ledger and sqlite: ledger, each with its backend's name."""
        self.made = getattr(self, "made", 0) + 1
        yield "files", ledger_import.open_item_target(f"files:{self.dir / f'root-{self.made}'}")
        yield "sqlite", ledger_import.open_item_target(
            f"sqlite:{private_dir(self.dir, f'db-{self.made}') / 'l.sqlite3'}")

    def test_a_version_2_ledger_imports_with_the_items_the_secretary_reads(self):
        source = self.write_secretary(SECRETARY_V2_LINES)
        for name, target in self.targets():
            with self.subTest(target=name):
                receipt = ledger_import.import_secretary(source, target)
                self.assertEqual(receipt, {"items": 2, "events": 5, "skipped": 1})
                self.assertEqual(model.project_items(target.item_events()), SECRETARY_V2_ITEMS)

    def test_a_ledger_that_moved_from_version_1_to_2_imports_whole(self):
        # The secretary wrote version 1 rows before deskstack D3 and version 2 rows after, into the same file. Its
        # reader numbers an item's events by their place in the file, so the version 2 rows of the version 1 item
        # it-20270110-00b2 carry seq 2 and 3.
        b2 = "it-20270110-00b2"
        lines = SECRETARY_LINES + SECRETARY_V2_LINES + [
            {"v": 2, "record": "item", "at": "2027-01-11T12:00:00+09:00", "op": "update", "item_id": b2, "seq": 2,
             "seen_at": "2027-01-11T12:00:00+09:00"},
            {"v": 2, "record": "item", "at": "2027-01-11T12:30:00+09:00", "op": "close", "item_id": b2, "seq": 3,
             "state": "done", "close_reason": "reply_received", "result_link": "mail:sample-co-7"}]
        source = self.write_secretary(lines)
        for name, target in self.targets():
            with self.subTest(target=name):
                receipt = ledger_import.import_secretary(source, target)
                self.assertEqual(receipt, {"items": 4, "events": 12, "skipped": 3})
                items = model.project_items(target.item_events())
                self.assertEqual(sorted(items), sorted(["it-20270110-00a1", b2, INVOICE, REPLY]))
                self.assertEqual({key: items[key] for key in (INVOICE, REPLY)}, SECRETARY_V2_ITEMS)
                self.assertEqual(items[b2], {
                    "item_id": b2, "kind": "awaiting_reply", "title": "Sample Co. answer", "state": "done",
                    "counterpart": "p-sample-buyer", "next_action": "none", "since": "2027-01-10T09:05:00+09:00",
                    "seen_at": "2027-01-11T12:00:00+09:00", "opened_at": "2027-01-10T09:05:00+09:00",
                    "updated_at": "2027-01-11T12:30:00+09:00", "closed": True, "close_reason": "reply_received",
                    "result_link": "mail:sample-co-7", "closed_at": "2027-01-11T12:30:00+09:00"})
                self.assertTrue(items["it-20270110-00a1"]["seen_folded"])

    def test_a_row_that_is_not_a_version_1_or_2_event_stops_the_import_before_any_write(self):
        good = SECRETARY_V2_LINES[0]
        bad_rows = {
            "record other than item": dict(good, record="task"),
            "no record": {key: value for key, value in good.items() if key != "record"},
            "seq as text": dict(good, seq="1"),
            "seq as a boolean": dict(good, seq=True),
            "no seq": {key: value for key, value in good.items() if key != "seq"},
            "unknown op": dict(good, op="reopen"),
            "version 3": dict(good, v=3),
            "a version 1 seen row": {"v": 1, "at": good["at"], "op": "seen", "item_id": INVOICE},
        }
        for case, row in bad_rows.items():
            for name, target in self.targets():
                with self.subTest(case=case, target=name):
                    source = self.write_secretary(SECRETARY_V2_LINES[1:3] + [row])
                    with self.assertRaises(model.Rejected):
                        ledger_import.import_secretary(source, target)
                    self.assertEqual(target.item_events(), [])

    def test_a_version_1_row_is_read_with_the_version_1_keys(self):
        # record and seq are row keys of version 2 only. On a version 1 row they are unknown item fields, as they were
        # before version 2 rows were accepted: an open that carries one is refused, and an update after the close that
        # carries one is not a seen mark.
        opened, closed = SECRETARY_LINES[0], SECRETARY_LINES[3]
        for name, target in self.targets():
            with self.subTest(case="open with record", target=name):
                with self.assertRaises(model.Rejected):
                    ledger_import.import_secretary(self.write_secretary([dict(opened, record="item")]), target)
                self.assertEqual(target.item_events(), [])
        for name, target in self.targets():
            with self.subTest(case="seen mark with seq", target=name):
                lines = SECRETARY_LINES[:4] + [dict(SECRETARY_LINES[4], seq=5)]
                receipt = ledger_import.import_secretary(self.write_secretary(lines), target)
                self.assertEqual(receipt, {"items": 2, "events": 4, "skipped": 1})
                item = model.project_items(target.item_events())["it-20270110-00a1"]
                self.assertEqual((item["closed_at"], "seen_folded" in item), (closed["at"], False))

    def test_the_cli_imports_a_version_2_ledger(self):
        source = self.write_secretary(SECRETARY_V2_LINES)
        run = subprocess.run([sys.executable, str(HERE / "ledger_import.py"), "--from", f"secretary:{source}",
                              "--to", f"files:{self.dir / 'root'}"], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), {"items": 2, "events": 5, "skipped": 1})
        target = ledger_import.open_item_target(f"files:{self.dir / 'root'}")
        self.assertEqual(model.project_items(target.item_events()), SECRETARY_V2_ITEMS)


class FakeRemote:
    def __init__(self):
        self.calls = []

    def call(self, function, op, *, deadline=None, **arguments):
        self.calls.append((function, op, json.loads(json.dumps(arguments))))
        return {"ok": True}


class ItemMirrorTests(Scratch):
    """The client config's "items" (plan section 4.6, decisions 18 and 21): nothing without it, metadata alone
    with it, and nothing on a work host or a host without the work-host overlay, whatever the config says."""

    def config(self, **extra):
        config = {**test_site.PERSONAL_CONFIG, "ledger_root": str(self.dir / "root"), **extra}
        path = self.dir / "client.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return config, path

    def mirror(self, config):
        remote = FakeRemote()
        return ledger_client.Mirror(config, state=self.dir / "client-state", remote_factory=lambda: remote), remote

    def write_items(self, on_saved):
        ledger = self.ledger(self.files_store(), on_saved=on_saved)
        return script(ledger)

    def test_metadata_sends_exactly_the_metadata_keys_and_no_item_text(self):
        config, _path = self.config(items="metadata")
        mirror, remote = self.mirror(config)
        self.write_items(mirror.item_saved)
        self.assertEqual(len(remote.calls), 6)
        for function, op, arguments in remote.calls:
            self.assertEqual((function, op), ("control", "item_mirror"))
            self.assertEqual(sorted(arguments["item"]), sorted(METADATA_KEYS))
            self.assertEqual(len(arguments["item"]), len(METADATA_KEYS))
        sent = json.dumps([call[2] for call in remote.calls], ensure_ascii=False)
        for text in PRIVATE_TEXT:
            self.assertNotIn(text, sent)
        first = remote.calls[0][2]["item"]
        self.assertEqual((first["op"], first["kind"], first["source_kind"], first["record"]),
                         ("item-open", "commitment", "conversation", "item"))
        update = remote.calls[2][2]["item"]
        self.assertEqual(update["checklist_counts"], {"done": 1, "todo": 1})

    def test_no_items_key_sends_nothing(self):
        config, _path = self.config()
        mirror, remote = self.mirror(config)
        self.write_items(mirror.item_saved)
        self.assertEqual(remote.calls, [])
        self.assertEqual(mirror.last["stopped"], "refused")

    def test_open_items_without_the_items_key_leaves_no_outbox(self):
        _config, path = self.config()
        with mock.patch.object(ledger_client, "open_remote", side_effect=AssertionError("no request")):
            ledger = ledger_store.open_items(self.dir / "root", client_config=path)
            script(ledger)
        self.assertFalse((self.dir / "client-state" / "outbox").exists())

    def test_open_items_with_metadata_mirrors_through_the_client(self):
        _config, path = self.config(items="metadata")
        remote = FakeRemote()
        with mock.patch.object(ledger_client, "open_remote", return_value=remote):
            ledger = ledger_store.open_items(self.dir / "root", client_config=path)
            script(ledger)
        self.assertEqual([op for _f, op, _a in remote.calls], ["item_mirror"] * 6)

    def test_a_work_config_refuses_items(self):
        config = {"schema": 1, "boundary": "work", "backend": "files", "items": "metadata"}
        path = self.dir / "work.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaises(ledger_client.ConfigError):
            ledger_client.read_config(path)
        with self.assertRaises(ledger_store.ConfigError):
            ledger_store.read_client_config(path)
        mirror, remote = self.mirror(config)
        self.write_items(mirror.item_saved)
        self.assertEqual(remote.calls, [])

    def test_items_other_than_metadata_or_without_dual_are_refused(self):
        for extra in ({"items": "full"}, {"items": True}, {"items": "metadata", "backend": "files"}):
            with self.subTest(extra=extra):
                _config, path = self.config(**extra)
                with self.assertRaises(ledger_client.ConfigError):
                    ledger_client.read_config(path)

    def test_a_host_the_overlay_lists_never_mirrors_even_when_configured(self):
        config, path = self.config(items="metadata")
        host = test_site.FIXTURE_WORK_HOSTS[0]
        with self.assertRaises(ledger_client.ConfigError):
            ledger_client.read_config(path, host=host)
        mirror, remote = self.mirror(config)
        ledger = self.ledger(self.files_store(), on_saved=lambda event, after: mirror.item_saved(event, after, host=host))
        script(ledger)
        self.assertEqual(remote.calls, [])
        self.assertEqual(mirror.last["stopped"], "refused")

    def test_a_host_without_the_overlay_never_mirrors_even_when_configured(self):
        config, _path = self.config(items="metadata")
        empty = private_dir(self.dir, "empty-site")
        with mock.patch.dict(os.environ, {"DESKSTACK_SITE_DIR": str(empty)}):
            mirror, remote = self.mirror(config)
            self.write_items(mirror.item_saved)
        self.assertEqual(remote.calls, [])
        self.assertEqual(mirror.last["stopped"], "refused")

    def test_a_personal_host_with_the_overlay_does_mirror(self):
        # Positive control for the two refusals above: the same config on a host the overlay counts as personal.
        config, _path = self.config(items="metadata")
        mirror, remote = self.mirror(config)
        self.write_items(mirror.item_saved)
        self.assertEqual(len(remote.calls), 6)

    def test_a_mirror_failure_never_fails_the_item_write(self):
        config, _path = self.config(items="metadata")
        mirror = ledger_client.Mirror(config, state=self.dir / "client-state",
                                      remote_factory=lambda: (_ for _ in ()).throw(RuntimeError("down")))
        ledger = self.ledger(self.files_store(), on_saved=mirror.item_saved)
        item = ledger.open("tracking", "Sample Co. watch")
        self.assertEqual(ledger.item(item["item_id"])["title"], "Sample Co. watch")


class BoardTests(Scratch):
    def dump(self, root):
        run = subprocess.run(["ruby", str(HERE / "board.rb"), "--dump-json", "--no-gh", "--state-dir", str(root)],
                             capture_output=True, text=True, timeout=60,
                             env={**os.environ, "COS_LEDGER_CONFIG": str(self.dir / "absent.json")})
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    @unittest.skipUnless(shutil.which("ruby"), "ruby is not installed")
    def test_the_board_shows_open_and_unseen_items_and_nothing_without_items(self):
        root = self.dir / "root"
        root.mkdir(mode=0o700)
        self.assertNotIn("secretary", self.dump(root))
        ledger = self.ledger(self.files_store())
        report, reply = script(ledger)
        done = ledger.open("tracking", "Sample Co. finished")["item_id"]
        ledger.close(done, "completed")
        board = self.dump(root)["secretary"]
        self.assertEqual([row["id"] for row in board["rows"]], [reply, done])   # report was marked seen
        self.assertEqual(board["counts"], {"open": 1, "needs": 0, "done": 1})
        self.assertEqual(board["rows"][0]["task_id"], TASK)


if __name__ == "__main__":
    unittest.main()
