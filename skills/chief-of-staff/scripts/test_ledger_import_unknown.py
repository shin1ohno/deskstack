"""ledger_import_unknown.py against the remote-inproc service (design 4.6).

The fixture ledger holds the task shapes found among lab-dev's 285 tasks the service does not know: terminal
with report_pending true, a stale live task and a needs-user one, beside one settled task (the shadow loop's
kind), one the dual write already mirrored, and tasks that must never be sent (not in the save format, a
secret-shaped value, still being written, no task.json).
"""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client  # noqa: E402
import ledger_import  # noqa: E402
import ledger_import_unknown as unknown  # noqa: E402
import ledger_model as model  # noqa: E402
import test_ledger_dual as dual  # noqa: E402

OWNER = "hc:default#t1"          # the legacy host's controller (session lab-dev)
DAY = 86400
NOW = time.time()


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def task_doc(task_id, state, report_pending, *, pane=None, extra=None, history=2):
    entries = [{"at": "2026-12-01T00:00:00+00:00", "state": "queued", "note": "Task created", "evidence": []}]
    entries += [{"at": f"2026-12-01T00:0{index}:00+00:00", "state": state, "note": f"step {index}", "evidence": []}
                for index in range(1, history)]
    task = {"id": task_id, "owner": OWNER, "topic": "topic " + task_id[:4], "cwd": "/tmp", "scope": "s",
            "acceptance": ["a"], "state": state, "max_attempts": 3,
            "attempts": [{"number": 1, "nonce": task_id, "pane": pane, "created_at": "2026-12-01T00:00:00+00:00"}]
            if pane else [],
            "history": entries, "fresh_worker": True, "created_at": "2026-12-01T00:00:00+00:00",
            "last_report": None, "report_pending": report_pending, "updated_at": "2026-12-01T00:05:00+00:00"}
    task.update(extra or {})
    return task


ACCEPTED = "a000000000000001"     # terminal, report never cleared: 236 of the 285
CANCELLED = "a000000000000002"    # terminal, report never cleared: 36
NEEDS_USER = "a000000000000003"   # needs-user (report_pending true): 7
REVIEWING = "a000000000000004"    # a live state, untouched for days: 4 reviewing, 2 starting
SETTLED = "b000000000000001"      # what the shadow loop imports
MIRRORED = "b000000000000002"     # what the dual write already sent
BAD_FORMAT = "c000000000000001"   # not in tasks.py's save format
SECRET = "c000000000000002"       # holds a secret-shaped value
ACTIVE = "c000000000000003"       # written a moment ago
NO_FILE = "c000000000000004"      # an id without a task.json
UNKNOWN = [ACCEPTED, CANCELLED, NEEDS_USER, REVIEWING]
EXCLUDED = [BAD_FORMAT, SECRET, ACTIVE, NO_FILE]


def write_task(root, task, data=None):
    folder = root / task["id"]
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "task.json"
    path.write_bytes(data if data is not None else model.render_task(task))
    path.chmod(0o600)
    return path


def age(root, task_id, seconds):
    """Set the mtime of the task dir and its entries to NOW - seconds."""
    stamp = NOW - seconds
    for path in [root / task_id, *(root / task_id).rglob("*")]:
        os.utime(path, (stamp, stamp), follow_symlinks=False)


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        os.chmod(self.base, 0o700)
        self.root = self.base / "root"
        self.root.mkdir(mode=0o700)
        self.state = self.base / "client-state"
        self.config = self.base / "client-config.json"
        self.store_path = self.base / "service.sqlite3"
        config = {"schema": 1, "boundary": "personal", "backend": "dual", "region": "ap-northeast-1",
                  "urls": dual.URLS, "roles": dual.ROLES, "source_profile": "test", "session_name": "lab-dev",
                  "transport": "inproc", "inproc_store": str(self.store_path),
                  "ledger_root": str(self.root.resolve())}
        self.config.write_text(json.dumps(config))
        patcher = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.config),
                                               "COS_LEDGER_STATE": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tasks = {
            ACCEPTED: task_doc(ACCEPTED, "accepted", True, pane="p1", history=4),
            CANCELLED: task_doc(CANCELLED, "cancelled", True),
            NEEDS_USER: task_doc(NEEDS_USER, "needs-user", True, pane="p2"),
            REVIEWING: task_doc(REVIEWING, "reviewing", False, pane="p3"),
            SETTLED: task_doc(SETTLED, "accepted", False),
            MIRRORED: task_doc(MIRRORED, "accepted", True),
            BAD_FORMAT: task_doc(BAD_FORMAT, "accepted", True),
            SECRET: task_doc(SECRET, "accepted", True, extra={"scope": "key AKIA" + "Q" * 16}),
            ACTIVE: task_doc(ACTIVE, "cancelled", True),
        }
        for task_id, task in self.tasks.items():
            data = json.dumps(task).encode() if task_id == BAD_FORMAT else None
            write_task(self.root, task, data)
        (self.root / ACCEPTED / "inbox" / "read").mkdir(mode=0o700, parents=True)
        (self.root / ACCEPTED / "inbox" / "read" / "1-10-aa.json").write_text('{"text":"read"}')
        (self.root / ACCEPTED / "checklist-1.json").write_text('{"items":[]}\n')
        # A worker file the client-side checks withhold: the task goes, that item stays on the host.
        (self.root / CANCELLED / "state-1.json").write_text('{"note": "AKIA' + 'Z' * 16 + '"}')
        for task_id in self.tasks:
            age(self.root, task_id, 8 * DAY)
        age(self.root, ACTIVE, 30)
        self.remote = ledger_client.open_inproc(config)
        self.addCleanup(self.remote.store.close)
        # The dual write already sent MIRRORED (a snapshot, as Mirror does for a task the service lacks).
        entry = ledger_client.mirror_request(b"", (self.root / MIRRORED / "task.json").read_bytes(), "fixture")
        self.remote.call(entry["function"], entry["op"], **entry["arguments"])
        self.ids = sorted(UNKNOWN + [MIRRORED] + EXCLUDED)

    # --- helpers ----------------------------------------------------------------------------------------

    def sink(self, **options):
        manifest = ledger_import.Manifest(self.state / unknown.MANIFEST, dual.URLS["control"])
        return ledger_import.RemoteSink(dual.URLS["control"], self.remote.credentials, region="ap-northeast-1",
                                        manifest=manifest, opener=self.remote.opener, **options)

    def count_rows(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.store_path)) as db:
            return db.execute("SELECT count(*) FROM items").fetchone()[0]

    def known(self, task_id):
        try:
            return self.remote.task(task_id)
        except model.Rejected:
            return None

    def dry_run(self, ids=None):
        return unknown.run(self.root, ids or self.ids, self.remote, now=NOW)

    def apply(self, ids=None, **options):
        sink = self.sink(**options)
        try:
            return unknown.run(self.root, ids or self.ids, self.remote, sink=sink, now=NOW), sink
        finally:
            sink.manifest.save()


class RootCauseTests(Fixture):
    def test_the_shadow_loop_leaves_unsettled_tasks_unknown(self):
        """The cause on lab-dev: the loop imports only settled tasks, so the others stay unknown."""
        sink = self.sink(pace=0)
        receipt = ledger_import.remote_import(self.root, sink, loop=True, now=NOW)
        self.assertTrue(receipt["complete"])
        self.assertIsNotNone(self.known(SETTLED))
        for task_id in UNKNOWN:
            self.assertIsNone(self.known(task_id), task_id)


class DryRunTests(Fixture):
    def test_dry_run_lists_the_writes_and_writes_nothing(self):
        before = self.count_rows()
        result = self.dry_run()
        self.assertEqual(self.count_rows(), before)
        rows = {row["id"]: row for row in result["rows"]}
        self.assertEqual(sorted(task_id for task_id, row in rows.items() if row.get("write") == "planned"), UNKNOWN)
        self.assertEqual(result["tasks_to_write"], 4)
        for task_id in UNKNOWN:
            keys = [tuple(key) for key in rows[task_id]["keys"]]
            self.assertEqual(keys[-1], model.head_key(task_id), "HEAD is written last")
            self.assertIn(model.event_key(task_id, 1), keys)
            self.assertEqual(rows[task_id]["items"], len(keys))
        self.assertIn(("W#" + ACCEPTED + "#1", "CHK"), [tuple(key) for key in rows[ACCEPTED]["keys"]])
        self.assertGreaterEqual(result["requests"], 8)   # items, then HEAD, per task
        self.assertEqual(result["withheld"], 1)
        self.assertNotIn(["W#" + CANCELLED + "#1", "HOOK"], rows[CANCELLED]["keys"])
        self.assertEqual([error["key"] for error in rows[CANCELLED]["errors"]], [["W#" + CANCELLED + "#1", "HOOK"]])

    def test_dry_run_classifies_what_it_does_not_send(self):
        rows = {row["id"]: row for row in self.dry_run()["rows"]}
        self.assertEqual({task_id: rows[task_id]["local"] for task_id in EXCLUDED},
                         {BAD_FORMAT: "not-save-format", SECRET: "withheld", ACTIVE: "active",
                          NO_FILE: "no-task-file"})
        self.assertEqual(rows[MIRRORED]["remote"], "known-equal")
        for task_id in EXCLUDED + [MIRRORED]:
            self.assertNotIn("write", rows[task_id])
        self.assertEqual(rows[ACCEPTED]["state"], "accepted")
        self.assertIs(rows[ACCEPTED]["report_pending"], True)
        self.assertEqual(rows[ACCEPTED]["owner"], OWNER)
        self.assertGreater(rows[ACCEPTED]["quiet_seconds"], 7 * DAY)


class ApplyTests(Fixture):
    def test_apply_imports_exactly_the_unknown_tasks_and_verify_is_equal(self):
        result, sink = self.apply(pace=0)
        self.assertTrue(result["complete"])
        self.assertEqual(result["write"], {"imported": 3, "imported-with-errors": 1})
        self.assertEqual({row["id"] for row in result["rows"] if row.get("write") == "imported-with-errors"},
                         {CANCELLED})
        self.assertGreater(sink.added, 0)
        report = unknown.verify(self.root, UNKNOWN + [MIRRORED], self.remote)
        self.assertTrue(report["all_equal"], report)
        for task_id in [BAD_FORMAT, SECRET, ACTIVE]:
            self.assertIsNone(self.known(task_id), task_id)

    def test_a_second_dry_run_after_the_first_pass_writes_nothing(self):
        """Idempotency: after a first pass the dry run plans no write, and a second apply adds nothing."""
        self.apply(pace=0)
        rows_before = self.count_rows()
        again = self.dry_run()
        self.assertEqual((again["tasks_to_write"], again["items"]), (0, 0))
        self.assertEqual(again["remote"], {"known-equal": 5})
        second, sink = self.apply(pace=0)
        self.assertEqual((second["tasks_to_write"], sink.requests, sink.added), (0, 0, 0))
        self.assertEqual(self.count_rows(), rows_before)

    def test_a_run_stopped_by_its_budget_is_completed_by_the_next(self):
        first, _sink = self.apply(pace=0, max_requests=3)
        self.assertFalse(first["complete"])
        self.assertIn("budget", first["write"])
        second, _sink = self.apply(pace=0)
        self.assertTrue(second["complete"])
        self.assertTrue(unknown.verify(self.root, UNKNOWN, self.remote)["all_equal"])

    def test_the_dual_write_continues_an_imported_task(self):
        """A later files write (tasks.py reported) reaches the service as an event, not a refused fallback."""
        self.apply(pace=0)
        path = self.root / ACCEPTED / "task.json"
        before = path.read_bytes()
        task = json.loads(before)
        task.update(report_pending=False, last_report={"at": "2026-12-18T00:00:00+00:00", "note": "told"})
        task["history"].append({"at": "2026-12-18T00:00:00+00:00", "state": "accepted",
                                "note": "Reported to user: told", "evidence": []})
        path.write_bytes(model.render_task(task))
        entry = ledger_client.mirror_request(before, path.read_bytes(), "reported")
        self.assertIn("event", entry["arguments"]["command"]["payload"])
        result = self.remote.call(entry["function"], entry["op"], **entry["arguments"])
        self.assertTrue(result.get("applied", True))
        self.assertEqual(unknown.verify(self.root, [ACCEPTED], self.remote)["verify"], {"equal": 1})

    def test_a_task_the_service_holds_differently_is_never_written(self):
        """The service holds MIRRORED with another key order than the file now has: reported, not overwritten."""
        path = self.root / MIRRORED / "task.json"
        task = json.loads(path.read_bytes())
        path.write_bytes(model.render_task(dict(reversed(list(task.items())))))
        age(self.root, MIRRORED, 8 * DAY)
        rows = {row["id"]: row for row in self.dry_run([MIRRORED])["rows"]}
        self.assertEqual(rows[MIRRORED]["remote"], "known-diverged")
        self.assertNotIn("write", rows[MIRRORED])
        self.assertEqual(unknown.verify(self.root, [MIRRORED], self.remote)["verify"], {"differs": 1})

    def test_verify_reports_unknown_before_the_import(self):
        report = unknown.verify(self.root, UNKNOWN + [NO_FILE], self.remote)
        self.assertEqual(report["verify"], {"no-task-file": 1, "unknown": 4})
        self.assertFalse(report["all_equal"])


class SelectionTests(Fixture):
    def test_ids_from_cache_takes_only_unknown_entries(self):
        cache = self.base / "read-cache" / "tasks"
        cache.mkdir(parents=True)
        (cache / (ACCEPTED + ".json")).write_text(json.dumps({"unknown_at": NOW}))
        (cache / (MIRRORED + ".json")).write_text(json.dumps({"task": {"id": MIRRORED}, "file": [1]}))
        (cache / (CANCELLED + ".json")).write_text(json.dumps({"slow_at": NOW}))
        (cache / "cursor.json").write_text("{}")
        (cache / "not-a-task.json").write_text(json.dumps({"unknown_at": NOW}))
        self.assertEqual(unknown.ids_from_cache(cache), [ACCEPTED])

    def test_ids_file_refuses_anything_but_task_ids(self):
        good = self.base / "ids.txt"
        good.write_text(f"# the 285\n{ACCEPTED}\n\n{CANCELLED}  # a comment\n{ACCEPTED}\n")
        self.assertEqual(unknown.ids_from_file(good), [ACCEPTED, CANCELLED])
        bad = self.base / "bad.txt"
        bad.write_text("../etc\n")
        with self.assertRaises(SystemExit):
            unknown.ids_from_file(bad)


class CliTests(Fixture):
    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = unknown.main(["--root", str(self.root), "--config", str(self.config), *args])
        return code, json.loads(out.getvalue())

    def test_dry_run_then_apply_then_verify_from_the_command_line(self):
        ids = self.base / "ids.txt"
        ids.write_text("\n".join(self.ids) + "\n")
        plan = self.base / "plan.json"
        before = self.count_rows()
        # ACTIVE was touched 30 s ago; the default quiet time (600 s) keeps it out.
        code, summary = self.cli("--dry-run", "--ids", str(ids), "--plan", str(plan))
        # Exit 1: the plan holds an item the real run would withhold (CANCELLED's worker file).
        self.assertEqual((code, summary["tasks_to_write"], summary["dry_run"], summary["withheld"]), (1, 4, True, 1))
        self.assertEqual(self.count_rows(), before)
        self.assertEqual(len(json.loads(plan.read_text())["rows"]), len(self.ids))
        code, summary = self.cli("--verify", "--ids", str(ids))
        self.assertEqual(code, 1)
        code, summary = self.cli("--apply", "--ids", str(ids), "--pace", "0")
        # CANCELLED's withheld worker file makes the exit status 1; its task record still went.
        self.assertEqual((code, summary["write"], summary["complete"]),
                         (1, {"imported": 3, "imported-with-errors": 1}, True))
        self.assertTrue((self.state / unknown.MANIFEST).is_file())
        verify_ids = self.base / "verify.txt"
        verify_ids.write_text("\n".join(UNKNOWN + [MIRRORED]) + "\n")
        code, summary = self.cli("--verify", "--ids", str(verify_ids))
        self.assertEqual((code, summary["verify"]), (0, {"equal": 5}))
        code, summary = self.cli("--dry-run", "--ids", str(ids))
        self.assertEqual((code, summary["tasks_to_write"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
