"""Importer, exporter and conservation checks on a small file ledger built like tasks.py writes it."""

import argparse
import collections
import contextlib
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger_conservation as conservation  # noqa: E402
import ledger_model as model  # noqa: E402
from ledger_core import Command, LocalLedger  # noqa: E402
from ledger_export import export_ledger  # noqa: E402
from ledger_import import import_ledger  # noqa: E402
from item_store import SqliteItemStore  # noqa: E402

OWNER = "/run/herdr.sock#w1:p1"
T1, T2 = "1111111111111111", "2222222222222222"
ORIGIN = {"request_key": "req-1", "action_id": "act-1", "source_sha256": "c" * 64, "receipt_sha256": "d" * 64,
          "predecessor": None}


def write(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    path.chmod(mode)


def build_ledger(root):
    root.chmod(0o700)
    check_body = b"all green\n"
    check = {"id": "abc123def456", "at": "2026-12-01T00:00:00+00:00", "file": f"/elsewhere/{T1}/check-1.txt",
             "sha256": hashlib.sha256(check_body).hexdigest(), "exit_status": 0, "passed": True, "note": "ok",
             "envelope_receipt": "r1"}
    lines, head = [], None
    entries = [{"kind": "member", "task_id": T1, "origin_receipt_sha256": "d" * 64},
               {"kind": "reserve", "task_id": T1, "attempt": 1, "nonce": "1" * 16},
               {"kind": "member", "task_id": T2, "origin_receipt_sha256": "d" * 64},
               {"kind": "reserve", "task_id": T1, "attempt": 2, "nonce": "2" * 16}]
    for number, entry in enumerate(entries, 1):
        line, head = model.lineage_row(number, head, {**entry, "request_key": "req-1", "action_id": "act-1"})
        lines.append(line)
    first = {"id": T1, "owner": OWNER, "topic": "first", "cwd": "/tmp", "scope": "s", "acceptance": ["a"],
             "state": "needs-user", "max_attempts": 3,
             "attempts": [{"number": 1, "nonce": "1" * 16, "pane": "w2:p1", "created_at": "t", "checks": [check]},
                          {"number": 2, "nonce": "2" * 16, "pane": "w2:p2", "created_at": "t"}],
             "history": [{"at": "2026-12-01T00:00:00+00:00", "state": "queued", "note": "Task created", "evidence": []},
                         {"at": "2026-12-01T00:01:00+00:00", "state": "starting", "note": "go", "evidence": []},
                         {"at": "2026-12-01T00:02:00+00:00", "state": "needs-user", "note": "ask", "evidence": [],
                          "rebind": {"from": "w2:p0", "to": "w2:p1"}}],
             "fresh_worker": True, "contract": "envelope-v1", "created_at": "2026-12-01T00:00:00+00:00",
             "last_report": None, "report_pending": True, "updated_at": "2026-12-01T00:02:00+00:00",
             "envelope": {"status": "done"}, "envelope_sha256": hashlib.sha256(b'{"status":"done"}\n').hexdigest(),
             "envelope_receipt": "r1", "linear": {"child": "abc-10", "parent": "ABC-1", "state": None, "history": []},
             "origin": ORIGIN, "lineage": {"members": [T1, T2], "spent_attempts": 0, "history_complete": False,
                                           "index_head": head},
             "pr": [{"url": "https://github.com/o/r/pull/1", "repo": "o/r", "number": 1, "added_at": "t"}]}
    second = {"id": T2, "owner": OWNER, "topic": "second ünïcode", "cwd": "/tmp", "scope": "s", "acceptance": [],
              "state": "accepted", "max_attempts": 3, "attempts": [],
              "history": [{"at": "2026-11-01T00:00:00+00:00", "state": "queued", "note": "Task created", "evidence": []}],
              "fresh_worker": True, "contract": "envelope-v1", "created_at": "2026-11-01T00:00:00+00:00",
              "last_report": {"at": "2026-11-02T00:00:00+00:00", "note": "told"}, "report_pending": False,
              "updated_at": "2026-11-02T00:00:00+00:00", "origin": ORIGIN,
              "lineage": {"members": [T1, T2], "spent_attempts": 0, "history_complete": False, "index_head": head}}
    for task in (first, second):
        write(root / task["id"] / "task.json", model.render_task(task))
        (root / task["id"]).chmod(0o700)
    write(root / T1 / "check-1.txt", check_body, 0o664)
    write(root / T1 / "inbox" / "1-100-aa.json", '{"text":"unread"}')
    write(root / T1 / "inbox" / "read" / "1-50-bb.json", '{"text":"read"}')
    write(root / T1 / "checklist-1.json", '{"items":[]}\n')
    write(root / T1 / "state-1.json", '{"turn":3}')
    write(root / T1 / "digest-1.json", '{"d":1}')
    write(root / T1 / "events-1.jsonl", '{"e":1}\n{"e":2}\n')
    write(root / T1 / "events-2.jsonl", '')
    write(root / T1 / "envelope-2.json", '{"status":"done"}\n')
    write(root / ".quota-lineage" / (model.lineage_origin_key(ORIGIN) + ".jsonl"), "".join(lines))
    (root / ".quota-lineage").chmod(0o700)
    write(root / "linear-parents.json", json.dumps({"ABC-1": {"project": "p"}}, indent=2) + "\n")
    write(root / "linear-projects.json", "{}\n")
    write(root / "journal" / "2026-12-08.md", "- 01:00 one\n- 02:00 two\n")


def skills_record(task_id=T1, attempt=1, **fields):
    """A skills-record-v1 of one received attempt, as the controller sends it."""
    record = {"schema": "skills-record-v1", "task_id": task_id, "attempt": attempt,
              "attempt_created_at": "2026-12-01T00:00:00+00:00", "received_at": "2026-12-02T00:00:00+00:00",
              "line_sha": "e" * 64, "host": "sample-host", "gate": "passed",
              "waivers": [{"at": "2026-12-02T00:00:00+00:00", "command": "receive", "reason": "names differ"}],
              "counts": {"used": 1, "skipped": 1, "missing": 0, "unnamed-fired": 0, "stale": 0},
              "entries": [{"skill": "tdd", "named": "now", "event": "bug-fix", "fired": "start", "status": "used",
                           "reason": None},
                          {"skill": "how", "named": "later", "event": "how-question", "fired": "end",
                           "status": "skipped", "reason": "event-did-not-occur"}]}
    return {**record, **fields}


class ImportExportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        base = Path(self.directory.name)
        base.chmod(0o700)
        self.frozen = base / "frozen"
        self.frozen.mkdir(mode=0o700)
        build_ledger(self.frozen)
        self.work = base / "work"
        self.work.mkdir(mode=0o700)
        self.db = self.work / "ledger.sqlite3"
        self.blobs = self.work / "blobs"
        self.store = SqliteItemStore(self.db)
        self.addCleanup(self.store.close)
        self.receipt = import_ledger(self.frozen, self.store, self.blobs)

    def test_import_has_no_errors_and_a_second_run_adds_nothing(self):
        self.assertEqual(self.receipt["errors"], [])
        self.assertEqual(self.receipt["conflicts"], [])
        self.assertEqual(self.receipt["tasks"], 2)
        again = import_ledger(self.frozen, self.store, self.blobs)
        self.assertEqual(again["added"], 0)
        self.assertEqual(again["existing"], self.receipt["added"] + self.receipt["existing"])

    def test_export_reproduces_every_file_byte_for_byte(self):
        exported = self.work / "exported"
        export_ledger(self.store, exported, self.blobs)
        self.assertEqual(conservation.tree(exported), conservation.tree(self.frozen))

    def test_all_conservation_checks_pass(self):
        report = conservation.run_all(self.frozen, self.store, self.blobs, self.work / "runs")
        self.assertEqual({c["check"]: c["failures"] for c in report["checks"] if not c["pass"]}, {})
        counts = {c["check"]: c for c in report["checks"]}
        self.assertEqual(counts["C2 per-task counts"]["history"], 4)
        self.assertEqual(counts["C4 worker facts"]["messages"], 2)
        self.assertEqual(counts["C5 evidence"]["resolved"], 1)
        self.assertEqual(counts["C6 lineage"]["spent_compared"], 1)

    def test_checks_pass_on_a_read_only_frozen_copy(self):
        """The task directory's frozen copy is read-only (files 0400, directories 0500), as the M3 freeze made it."""
        paths = sorted(self.frozen.rglob("*"), key=lambda p: len(p.parts), reverse=True) + [self.frozen]
        modes = {path: path.stat().st_mode for path in paths}
        self.addCleanup(lambda: [path.chmod(mode) for path, mode in sorted(modes.items(), key=lambda kv: len(kv[0].parts))])
        for path in paths:
            path.chmod(0o500 if path.is_dir() else 0o400)
        report = conservation.run_all(self.frozen, self.store, self.blobs, self.work / "read-only")
        self.assertEqual({c["check"]: c["failures"] for c in report["checks"] if not c["pass"]}, {})
        self.assertEqual({c["check"]: c for c in report["checks"]}["C6 lineage"]["spent_compared"], 1)

    def parity(self, endpoint):
        """Run the checks with this --parity-endpoint: (exit code, calls that reached the table client)."""
        calls = []

        class Table:
            def __init__(self, table, *, endpoint):
                calls.append(("open", endpoint))

            def delete_table(self):
                calls.append(("delete_table", None))
                raise SystemExit(0)  # the first table call; the rest of the check needs a server

        with mock.patch("item_store.DynamoItemStore", Table), contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ended:
            conservation.main(["--frozen", str(self.frozen), "--store", "sqlite:" + str(self.db), "--blobs",
                               str(self.blobs), "--work", str(self.work / "parity"), "--parity-endpoint", endpoint])
        return ended.exception.code, calls

    def test_a_parity_endpoint_on_another_host_is_refused_before_any_table_call(self):
        """The parity check deletes and re-creates its table, so it may only reach a server on this machine."""
        near, far = "127.0.0.1", "sample.example"
        hosts = ("dynamodb." + far, "192.0.2." "1:8000", near + "." + far, "localhost." + far, near + "@" + far,
                 near + ":8000@" + far, far + "@" + near, "0.0.0.0:8000", "[2001:db8::1]:8000", "", "[::1",
                 # a parser that reads only the brackets takes these for ::1; the connection goes to the whole name
                 "[::1]." + far, far + "[::1]", "[::1]" + far + ":8000",
                 near + ":", near + ":x", "localhost:80:80", "127.0.0.256", "127.1", "[::1%25lo]", "[::ffff:" + near + "]")
        for endpoint in (*("http://" + host for host in hosts), "https://" + far, "ftp://" + near, near + ":8000"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.parity(endpoint), (2, []))
                self.assertFalse((self.work / "parity").exists())

    def test_a_parity_endpoint_on_this_machine_reaches_the_table(self):
        for endpoint in ("http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000", "http://127.0.0.1",
                         "http://localhost", "http://[::1]", "http://" + "127.8." "9.10:8000"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.parity(endpoint), (0, [("open", endpoint), ("delete_table", None)]))

    def listen(self):
        """A server on a loopback port that refuses every table call: (its port, the calls it received)."""
        calls = []

        class Refuses(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(self.headers["X-Amz-Target"].rpartition(".")[2])
                body = b'{"__type": "x#AccessDeniedException"}'
                self.send_response(400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Refuses)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1], calls

    def test_the_parity_calls_never_go_through_a_proxy(self):
        """A proxy would send them to whatever runs on the loopback address of its own machine."""
        (table, reached), (proxy, proxied) = self.listen(), self.listen()
        urllib.request.install_opener(None)  # an opener made earlier has read the environment already
        self.addCleanup(urllib.request.install_opener, None)
        environment = {name: value for name, value in os.environ.items() if not name.lower().endswith("_proxy")}
        environment["http_proxy"] = environment["all_proxy"] = f"http://127.0.0.1:{proxy}"
        with mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(model.Rejected):
            conservation.main(["--frozen", str(self.frozen), "--store", "sqlite:" + str(self.db), "--blobs",
                               str(self.blobs), "--work", str(self.work / "parity"),
                               "--parity-endpoint", f"http://127.0.0.1:{table}"])
        self.assertEqual((reached, proxied), (["DeleteTable"], []))

    def test_each_negative_control_fails_its_check(self):
        outcomes = conservation.negative_controls(self.frozen, str(self.db), self.blobs, self.work / "neg")
        self.assertEqual(len(outcomes), 10)
        self.assertEqual([o["control"] for o in outcomes if not o["failed_as_required"]], [])

    def test_imported_tasks_accept_kernel_commands_and_keep_the_lineage_chain(self):
        ledger = LocalLedger(self.store)
        epoch = ledger.claim_lease(OWNER)
        head = self.store.get(*model.lineage_head_key(model.lineage_origin_key(ORIGIN)))
        self.assertEqual(head["spent_keys"], [f"{T1}:1", f"{T1}:2"])
        ledger.submit(Command("attempt", T1, "r-third", OWNER, epoch, None, {"reason": "third"}))
        with self.assertRaises(model.Rejected):
            ledger.submit(Command("update", T1, "r-x", OWNER, epoch, None, {"state": "retry", "note": "n",
                                                                           "evidence": ["e"]}))
            ledger.submit(Command("attempt", T1, "r-fourth", OWNER, epoch, None, {"reason": "fourth"}))
        exported = self.work / "after-attempt"
        export_ledger(self.store, exported, self.blobs)
        import tasks
        index = tasks.read_lineage_index(exported, ORIGIN)
        self.assertEqual(len(index["entries"]), 5)
        self.assertEqual(index["heads"][-1], ledger.task(T1)["lineage"]["index_head"])
        self.assertEqual(tasks.lineage_snapshot(exported, tasks.read_task(exported, T1))["spent"], 3)

    def test_the_source_is_never_written(self):
        before = {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.frozen.rglob("*")}
        import_ledger(self.frozen, self.store, self.blobs)
        after = {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.frozen.rglob("*")}
        self.assertEqual(before, after)


class SkillsRecordFilesTests(unittest.TestCase):
    """The skills records of a ledger as files: skills-records/<month>.jsonl, one record per line in key order."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.base.chmod(0o700)
        source = self.base / "source"
        source.mkdir(mode=0o700)
        build_ledger(source)
        second = json.loads((source / T2 / "task.json").read_bytes())
        second["attempts"] = [{"number": 1, "nonce": "3" * 16, "pane": "w2:p3", "created_at": second["created_at"]}]
        write(source / T2 / "task.json", model.render_task(second))
        first = self.open("first")
        import_ledger(source, first, self.base / "blobs")
        ledger = LocalLedger(first)
        # U+2028 and U+0085 end a line for str.splitlines, and a JSON string may hold them unescaped.
        self.records = [skills_record(T1, 1), skills_record(T1, 2, gate="waived", counts=None, entries=[
            {"status": "missing", "situation": "two\u2028lines\u0085here"}])]
        self.older = skills_record(T2, 1, attempt_created_at="2026-11-01T00:00:00+00:00")
        for record in (*self.records, self.older):
            ledger.skills_record(OWNER, record)
        self.frozen = self.base / "frozen"
        self.exported = export_ledger(first, self.frozen, self.base / "blobs")

    def open(self, name):
        store = SqliteItemStore(self.base / (name + ".sqlite3"))
        self.addCleanup(store.close)
        return store

    def imported(self):
        store = self.open("again")
        return store, import_ledger(self.frozen, store, self.base / "blobs")

    def test_the_export_writes_one_file_per_month(self):
        self.assertEqual(self.exported["skills_records"], 3)
        lines = {path.name: [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n")[:-1]]
                 for path in (self.frozen / "skills-records").iterdir()}
        self.assertEqual(lines, {"2026-11.jsonl": [self.older], "2026-12.jsonl": self.records})

    def test_an_exported_record_is_imported_and_a_second_import_adds_nothing(self):
        store, receipt = self.imported()
        self.assertEqual((receipt["errors"], receipt["conflicts"]), ([], []))
        self.assertEqual(LocalLedger(store).skills_records("2026-12"), {"records": self.records, "next": None})
        self.assertEqual(LocalLedger(store).skills_records("2026-11"), {"records": [self.older], "next": None})
        self.assertEqual(import_ledger(self.frozen, store, self.base / "blobs")["added"], 0)

    def test_a_received_record_newer_than_an_imported_one_replaces_it(self):
        store, _receipt = self.imported()
        newer = skills_record(T1, 1, received_at="2026-12-03T00:00:00+00:00", host="other-host")
        self.assertTrue(LocalLedger(store).skills_record(OWNER, newer).applied)
        self.assertEqual(LocalLedger(store).skills_records("2026-12")["records"][0], newer)

    def test_a_file_that_the_export_would_not_write_is_an_error_and_imports_nothing(self):
        path = self.frozen / "skills-records" / "2026-12.jsonl"
        good = path.read_bytes()
        line = good[:good.index(b"\n") + 1]
        for name, data in (("a torn last line", good[:-1]), ("a line that is not JSON", good + b"{\n"),
                           ("a record of another month", (self.frozen / "skills-records" / "2026-11.jsonl").read_bytes()),
                           ("one record twice", line + line), ("a byte that is not UTF-8", good + b"\xff\n"),
                           ("a path", line.replace(b'"event":', b'"path":"/p","event":', 1))):
            with self.subTest(name):
                write(path, data)
                store = self.open(name.replace(" ", "-"))
                receipt = import_ledger(self.frozen, store, self.base / "blobs")
                self.assertEqual([error.get("skills_records") for error in receipt["errors"]],
                                 ["skills-records/2026-12.jsonl"])
                self.assertEqual(LocalLedger(store).skills_records("2026-12")["records"], [])
                self.assertEqual(len(LocalLedger(store).skills_records("2026-11")["records"]), 1)

    def test_a_freeze_copies_the_records(self):
        with contextlib.redirect_stdout(io.StringIO()):
            conservation.main(["--freeze", str(self.frozen), "--to", "files:" + str(self.base / "copy")])
        self.assertEqual(conservation.tree(self.base / "copy"), conservation.tree(self.frozen))

    def test_the_checks_of_a_ledger_with_records_add_c15(self):
        store, _receipt = self.imported()
        report = conservation.run_all(self.frozen, store, self.base / "blobs", self.base / "runs")
        self.assertEqual({c["check"]: c["failures"] for c in report["checks"] if not c["pass"]}, {})
        last = report["checks"][-1]
        self.assertEqual((last["check"], last["records"], last["months"]), ("C15 skills records", 3, 2))

    def test_a_lost_or_altered_record_fails_c15(self):
        store, _receipt = self.imported()
        controls = conservation.negative_controls(self.frozen, str(store.path), self.base / "blobs", self.base / "neg")
        lost = [control for control in controls if control["check"] == "C15 skills records"]
        self.assertEqual([control["failed_as_required"] for control in lost], [True])
        self.assertIn("deleted SKR#", lost[0]["injected"])
        for name, damage in (
                ("lost month index", "DELETE FROM items WHERE pk = 'IDX#SKR' AND sk = '2026-11'"),
                ("altered time", "UPDATE items SET body = json_set(body, '$.ver', 1) WHERE pk = 'SKR#2026-11'"),
                ("altered record", "UPDATE items SET body = replace(body, 'sample-host', 'x') WHERE pk = 'SKR#2026-11'")):
            with self.subTest(name):
                copy = conservation.copy_store(store.path, self.base / (name.replace(" ", "-") + ".sqlite3"))
                self.addCleanup(copy.close)
                self.assertTrue(conservation.c15_skills_records(self.frozen, copy)["pass"])
                self.assertEqual(copy.connection.execute(damage).rowcount, 1)
                self.assertFalse(conservation.c15_skills_records(self.frozen, copy)["pass"])


class FreezeTests(unittest.TestCase):
    """ledger_conservation.py --freeze (M9 plan d6f96c738c684dad T5): a copy of the files that the importer reads."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.source = self.base / "source"
        self.source.mkdir(mode=0o700)
        build_ledger(self.source)

    def freeze(self, name="frozen", *options):
        """(exit code, the printed object, the copy)."""
        target, out = self.base / name, io.StringIO()
        with contextlib.redirect_stdout(out):
            code = conservation.main(["--freeze", str(self.source), "--to", "files:" + str(target), *options])
        return code, json.loads(out.getvalue()), target

    def failures(self, root, name):
        """{check: failures} of C1-C10 on root, imported into a store of its own."""
        work = self.base / name
        work.mkdir(mode=0o700)
        store = SqliteItemStore(work / "ledger.sqlite3")
        self.addCleanup(store.close)
        import_ledger(root, store, work / "blobs")
        report = conservation.run_all(root, store, work / "blobs", work / "runs")
        return {check["check"]: check["failures"] for check in report["checks"] if not check["pass"]}

    def test_a_file_the_importer_does_not_read_fails_c10_until_the_ledger_is_frozen(self):
        extra = f"{T1}/envelope-1.fixed.json"
        write(self.source / extra, '{"status":"done"}\n')
        self.assertEqual(self.failures(self.source, "before"),
                         {"C10 round trip": [{"file": extra, "frozen": True, "exported": False}]})
        (self.source / conservation.OWNER_INDEX).unlink(missing_ok=True)   # written by the lists that C10 runs
        kept = set(conservation.tree(self.source)) - {extra}
        code, printed, frozen = self.freeze()
        self.assertEqual((code, printed), (0, {"files": len(kept) + 1, "kept": len(kept), "left_out": 1}))
        self.assertEqual(self.failures(frozen, "after"), {})

    def test_a_freeze_copies_every_kind_of_file_the_importer_reads(self):
        code, printed, frozen = self.freeze()
        whole = conservation.tree(self.source)
        self.assertEqual((code, printed), (0, {"files": len(whole), "kept": len(whole), "left_out": 0}))
        self.assertEqual(conservation.tree(frozen), whole)
        self.assertEqual({path.stat().st_mode & 0o077 for path in [frozen, *frozen.rglob("*")]}, {0})

    def test_the_files_left_out_are_named_in_the_report(self):
        write(self.source / T1 / "brief-1.md", "brief")
        write(self.source / "notes.txt", "notes")
        report = self.base / "report.json"
        _code, printed, _frozen = self.freeze("frozen", "--out", str(report))
        self.assertEqual(printed["left_out"], 2)
        self.assertEqual(json.loads(report.read_text())["left_out_files"], [f"{T1}/brief-1.md", "notes.txt"])

    def test_a_worker_tree_is_not_searched_and_may_hold_the_copy(self):
        write(self.source / T1 / "work" / "repo" / "file.txt", "a worker's checkout")
        whole = len(conservation.tree(self.source)) - 1
        target = self.source / T1 / "work" / "frozen"
        code, printed, _frozen = self.freeze(target)
        self.assertEqual((code, printed), (0, {"files": whole, "kept": whole, "left_out": 0}))
        self.assertEqual(len(conservation.tree(target)), whole)

    def test_a_task_that_the_remote_import_withholds_is_frozen(self):
        path = self.source / T1 / "task.json"   # the task with worker files
        task = json.loads(path.read_bytes())
        task["scope"] = "AKIA" + "ABCDEFGHIJKLMNOP"   # shaped like a secret: RemoteSink would not send it
        write(path, model.render_task(task))
        with self.assertRaises(model.SecretDetected):
            model.scan_secrets(task, "task")
        _code, _printed, frozen = self.freeze()
        self.assertEqual(conservation.tree(frozen), conservation.tree(self.source))

    def test_a_freeze_writes_only_into_an_empty_directory_and_never_into_the_source(self):
        before = {str(path): (path.stat().st_mtime_ns, path.stat().st_size) for path in self.source.rglob("*")}
        _code, _printed, frozen = self.freeze()
        write(frozen / "mine.txt", "kept")
        first = conservation.tree(frozen)
        with self.assertRaisesRegex(SystemExit, "not empty"):
            self.freeze()
        self.assertEqual(conservation.tree(frozen), first)
        self.assertEqual({str(path): (path.stat().st_mtime_ns, path.stat().st_size)
                          for path in self.source.rglob("*")}, before)


def selection(index):
    """One quota_selection_history entry the size tasks.py writes (about 2 KiB): the previous selection."""
    return {"source": {"path": f"/state/{T2}/selection-{index}.json", "sha256": "e" * 64},
            "context": {"task": T2, "attempt": 1, "lineage_digest": "f" * 64, "index_head": "a" * 64,
                        "policy": "auto-v1", "route": "agent", "candidates": ["claude", "codex", "agy"]},
            "decision": {"issued_at": 1797843681 + index, "expires_at": 1797843741 + index,
                         "outcome": {"status": "selected", "selected": "claude", "model": "opus", "effort": "high"},
                         "reason": "Implementation, ambiguous, multi-file or migration " * 6},
            "signals": {name: {"remaining": 0.5, "reset_at": 1797850000, "observed_at": 1797843600, "note": "n" * 120}
                        for name in ("claude", "codex", "agy")},
            "excluded": [{"kind": name, "reason": "r" * 150} for name in ("gemini", "local")],
            "reservation": {"attempt": 1, "nonce": "8" * 16}}


class LargeSnapshotTests(unittest.TestCase):
    """A task whose fields do not fit in one event: the controller renewed its quota selection about 50 times
    while its worker waited, and each renewal kept the previous selection in quota_selection_history."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.base.chmod(0o700)
        self.source = self.base / "source"
        self.source.mkdir(mode=0o700)
        build_ledger(self.source)

    def grow(self, entries):
        path = self.source / T2 / "task.json"
        task = json.loads(path.read_bytes())
        task["quota_selection_history"] = entries
        write(path, model.render_task(task))
        return task

    def test_a_task_larger_than_one_event_is_frozen_imported_and_exported_byte_for_byte(self):
        task = self.grow([selection(index) for index in range(50)])
        snapshot = {key: [] if key == "history" else value for key, value in task.items()}
        self.assertGreater(len(json.dumps(snapshot, separators=(",", ":")).encode()), model.EVENT_PAYLOAD_LIMIT)
        frozen, out = self.base / "frozen", io.StringIO()
        with contextlib.redirect_stdout(out):
            code = conservation.main(["--freeze", str(self.source), "--to", "files:" + str(frozen)])
        self.assertEqual(code, 0)
        self.assertEqual(conservation.tree(frozen), conservation.tree(self.source))
        work = self.base / "work"
        work.mkdir(mode=0o700)
        store = SqliteItemStore(work / "ledger.sqlite3")
        self.addCleanup(store.close)
        receipt = import_ledger(frozen, store, work / "blobs")
        self.assertEqual((receipt["tasks"], receipt["errors"]), (2, []))
        events = store.query("T#" + T2, prefix="EV#")
        self.assertEqual([item for item in events if len(item["doc"].encode()) > model.EVENT_PAYLOAD_LIMIT], [])
        self.assertEqual(model.render_task(model.project([json.loads(item["doc"]) for item in events])),
                         model.render_task(task))
        report = conservation.run_all(frozen, store, work / "blobs", work / "runs")
        self.assertEqual({c["check"]: c["failures"] for c in report["checks"] if not c["pass"]}, {})
        self.assertEqual(import_ledger(frozen, store, work / "blobs")["added"], 0)

    def test_one_entry_larger_than_an_event_is_still_refused(self):
        self.grow([selection(0), {"note": "x" * model.EVENT_PAYLOAD_LIMIT}])
        work = self.base / "work"
        work.mkdir(mode=0o700)
        store = SqliteItemStore(work / "ledger.sqlite3")
        self.addCleanup(store.close)
        with self.assertRaisesRegex(model.Rejected, "event payload exceeds"):
            import_ledger(self.source, store, work / "blobs")


OPENED = []   # the lists that opened_task_files fills now; an audit hook stays for the life of the process


def note_open(event, args):
    if event == "open" and OPENED and isinstance(args[0], (str, os.PathLike)):
        path = Path(args[0])
        if path.name == "task.json":
            OPENED[-1][path.parent.name] += 1


sys.addaudithook(note_open)


@contextlib.contextmanager
def opened_task_files():
    """{task id: how many times its task.json was opened, under any root} while the block ran."""
    OPENED.append(collections.Counter())
    try:
        yield OPENED[-1]
    finally:
        OPENED.pop()


def add_request(root, number):
    """One more task in root, with a lineage of its own that has one spent attempt. Its id."""
    task_id = f"{number:016x}"
    origin = {**ORIGIN, "request_key": f"added-{number}"}
    lines, head = [], None
    for sequence, entry in enumerate([{"kind": "member", "task_id": task_id, "origin_receipt_sha256": "d" * 64},
                                      {"kind": "reserve", "task_id": task_id, "attempt": 1, "nonce": "1" * 16}], 1):
        line, head = model.lineage_row(sequence, head, {**entry, "request_key": origin["request_key"],
                                                        "action_id": origin["action_id"]})
        lines.append(line)
    task = json.loads((root / T2 / "task.json").read_bytes())
    task.update(id=task_id, origin=origin, attempts=[{"number": 1, "nonce": "1" * 16, "created_at": "t"}],
                lineage={"members": [task_id], "spent_attempts": 0, "history_complete": False, "index_head": head})
    write(root / task_id / "task.json", model.render_task(task))
    write(root / ".quota-lineage" / (model.lineage_origin_key(origin) + ".jsonl"), "".join(lines))
    return task_id


class ManyRequestsTests(unittest.TestCase):
    """The checks on a ledger with more than one request: what they cost, and what C6 still has to find. A release
    runs them on a copy of the whole ledger within a time limit."""

    def ledger(self, requests):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        base.chmod(0o700)
        self.frozen, self.exported, self.work = base / "frozen", base / "exported", base / "work"
        self.frozen.mkdir(mode=0o700)
        build_ledger(self.frozen)
        self.added = [add_request(self.frozen, number) for number in range(1, requests + 1)]
        store = SqliteItemStore(base / "ledger.sqlite3")
        self.addCleanup(store.close)
        self.assertEqual(import_ledger(self.frozen, store, base / "blobs")["errors"], [])
        export_ledger(store, self.exported, base / "blobs")
        self.store = store
        self.tasks = conservation.frozen_tasks(self.frozen)

    def lineage(self):
        return conservation.c6_lineage(self.frozen, self.exported, self.tasks, self.store,
                                       conservation.lineage_view(self.frozen, self.work)[0])

    def test_c6_opens_a_task_file_as_often_for_many_requests_as_for_one(self):
        opened = {}
        for requests in (1, 6):
            self.ledger(requests)
            view, _copied = conservation.lineage_view(self.frozen, self.work)
            with opened_task_files() as files:
                verdict = conservation.c6_lineage(self.frozen, self.exported, self.tasks, self.store, view)
            self.assertEqual((verdict["pass"], verdict["origins"], verdict["spent_compared"]),
                             (True, requests + 1, requests + 1))
            opened[requests] = files[T1]
        self.assertGreater(opened[1], 0)
        self.assertEqual(opened[6], opened[1])

    def test_c10_builds_as_many_parsers_for_many_tasks_as_for_a_few(self):
        built, init = {}, argparse.ArgumentParser.__init__
        for requests in (1, 6):
            self.ledger(requests)
            with mock.patch.object(argparse.ArgumentParser, "__init__", autospec=True, side_effect=init) as parsers:
                verdict = conservation.c10_round_trip(self.frozen, self.exported, self.tasks)
            self.assertEqual((verdict["pass"], verdict["commands"], verdict["command_errors_both_sides"]),
                             (True, requests + 3, 0))
            built[requests] = parsers.call_count
        self.assertGreater(built[1], 0)
        self.assertEqual(built[6], built[1])

    def test_c6_fails_for_the_one_request_with_another_member_that_gained_an_attempt_in_the_export(self):
        self.ledger(3)
        self.assertTrue(self.lineage()["pass"])
        path = self.exported / T2 / "task.json"
        task = json.loads(path.read_bytes())
        task["attempts"].append({"number": 1, "nonce": "2" * 16, "created_at": "t"})
        write(path, model.render_task(task))
        self.assertEqual([(row["frozen_spent"], row["exported_spent"], row["store_spent"])
                          for row in self.lineage()["failures"]], [(2, 3, 2)])

    def test_c6_fails_when_the_export_lacks_a_member_of_a_lineage(self):
        self.ledger(2)
        path = self.exported / T2 / "task.json"
        path.rename(path.with_name("task.json.lost"))
        verdict = self.lineage()
        self.assertEqual([(row["frozen_spent"], row["exported_spent"]) for row in verdict["failures"]],
                         [(2, "error: lineage history is missing")])

    def test_c6_fails_for_every_request_when_an_exported_task_file_is_torn(self):
        self.ledger(2)
        path = self.exported / self.added[0] / "task.json"
        write(path, path.read_bytes()[:-40])
        verdict = self.lineage()
        self.assertEqual((verdict["origins"], verdict["failure_count"]), (3, 3))
        self.assertEqual({row["exported_spent"][:7] for row in verdict["failures"]}, {"error: "})
        self.assertEqual({type(row["frozen_spent"]) for row in verdict["failures"]}, {int})


if __name__ == "__main__":
    unittest.main()
