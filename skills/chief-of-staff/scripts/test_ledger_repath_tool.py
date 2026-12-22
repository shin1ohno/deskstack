"""ledger_repath.py: the finished tasks of a ledger name its new place, in the files and in the service.

Every case runs the tool's main() on a ledger of its own: a home directory with the ledger at its new place and the
old place as a link to it, a client state directory, and a service that lambda_handler answers in this process over a
SQLite store. No case reaches a real service, the real ledger or the real import timer (`systemctl` is a script that
prints what the case wrote). The rewritten tasks are written out here, not computed by the code under test. A kill is
a child process that ends at the named step with os._exit, so nothing of it is cleaned up. The write that
comes in between is a real `tasks.py reported`."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lambda_handler  # noqa: E402
import ledger_client  # noqa: E402
import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_repath as tool  # noqa: E402
import ledger_store  # noqa: E402
from item_store import SqliteItemStore, TooLarge  # noqa: E402
from ledger_core import Command, LocalLedger  # noqa: E402
from test_quota import fixture_caller  # noqa: E402
from test_remote_store import LIVE, URLS  # noqa: E402

from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()

OWNER = "/socket#w1:p1"
OLD, NEW = "/.local/state/chief-of-staff", "/.local/state/deskstack/ledger"
DONE, MIXED, LIVE_TASK, CLEAN = "a" * 16, "b" * 16, "c" * 16, "d" * 16
AT = "2026-12-23T00:00:07+00:00"
EVIDENCE = b"all green\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ToolCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.base.chmod(0o700)
        self.home = self.base / "home"
        self.root = self.home / NEW[1:]
        self.root.mkdir(mode=0o700, parents=True)
        (self.home / OLD[1:]).symlink_to("deskstack/ledger")
        self.state = self.base / "client-state"
        self.service, self.down = self.base / "service.sqlite3", self.base / "down"
        self.config = self.base / "client-config.json"
        self.config.write_text(json.dumps({
            **LIVE, "backend": "dual", "transport": "inproc", "inproc_store": str(self.service),
            "inproc_fail": str(self.down), "ledger_root": str(self.root)}))
        self.units = self.base / "units"      # one "<unit> <state>" per line; a unit that is not there is inactive
        self.units.write_text("")
        systemctl = self.base / "bin" / "systemctl"
        systemctl.parent.mkdir()
        systemctl.write_text("#!/bin/sh\nfor unit; do :; done\n"
                             f"found=$(sed -n \"s/^$unit //p\" '{self.units}')\necho \"${{found:-inactive}}\"\n")
        systemctl.chmod(0o755)
        environ = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "COS_LEDGER_CONFIG": str(self.config), "COS_LEDGER_STATE": str(self.state),
            "COS_STATE_DIR": str(self.root), "COS_CALLER_CONTEXT": fixture_caller(str(self.base), OWNER),
            "PATH": f"{systemctl.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"})
        environ.start()
        self.addCleanup(environ.stop)

        self.old, self.new = {}, {}      # task id: the bytes of its task.json before and after the rewrite
        for task_id, state in ((DONE, "accepted"), (LIVE_TASK, "reviewing")):
            self.add(task_id, self.task_at(OLD, task_id, state), self.task_at(NEW, task_id, state))
        both = self.task_at(NEW, MIXED, "cancelled")
        self.add(MIXED, {**both, "topic": f"{self.home}{OLD}/a then {self.home}{NEW}/b"},
                 {**both, "topic": f"{self.home}{NEW}/a then {self.home}{NEW}/b"})
        clean = {**self.task_at(NEW, CLEAN, "accepted"), "topic": f"{self.home}{OLD}-v2 stays"}
        self.add(CLEAN, clean, clean)
        self.store = SqliteItemStore(str(self.service))
        self.addCleanup(self.store.close)
        ledger_import.import_ledger(self.root, self.store)

        self.asked, self.answers = [], {}    # the operations sent; {operation: function(request) that may answer}
        handle = lambda_handler.handle

        def observed(event, **options):
            body = json.loads(event["body"])
            op = body["command"]["type"] if body["op"] == "submit" else body["op"]
            self.asked.append(op)
            answer = self.answers[op](body) if op in self.answers else None
            return handle(event, **options) if answer is None else answer
        observer = mock.patch.object(lambda_handler, "handle", observed)
        observer.start()
        self.addCleanup(observer.stop)

    # --- the ledger of a case ---

    def task_at(self, place, task_id, state):
        folder = f"{self.home}{place}/{task_id}"
        return {"id": task_id, "owner": OWNER, "topic": f"Read {folder}/plan.md", "cwd": "/tmp", "scope": f"~{place}.",
                "acceptance": ["a"], "state": state, "max_attempts": 3,
                "attempts": [{"number": 1, "pane": f"w1:{task_id[:2]}", "checks": [
                    {"id": "abc123def456", "file": f"{folder}/check.txt", "sha256": sha(EVIDENCE), "passed": True}]}],
                "history": [{"at": AT, "state": "queued", "note": "Task created", "evidence": []},
                            {"at": AT, "state": state, "note": f"see `{folder}`", "evidence": [f"{folder}/é.json"]}],
                "fresh_worker": False, "contract": "legacy", "created_at": AT, "last_report": None,
                "report_pending": True, "updated_at": AT, "quota_policy": "legacy",
                "workspace_mode": "no_repository"}

    def add(self, task_id, old, new):
        self.old[task_id], self.new[task_id] = model.render_task(old), model.render_task(new)
        (self.root / task_id).mkdir(mode=0o700)
        (self.root / task_id / "check.txt").write_bytes(EVIDENCE)
        self.path(task_id).write_bytes(self.old[task_id])

    def path(self, task_id):
        return self.root / task_id / "task.json"

    def files(self):
        return {task_id: self.path(task_id).read_bytes() for task_id in self.old}

    def held(self, task_id):
        """The bytes of the task.json that the service would give back; None when it has no such task."""
        ledger = LocalLedger(self.store)
        return model.render_task(ledger.task(task_id)) if ledger.head(task_id) else None

    def assert_at(self, **places):
        """Each task's file and its record in the service are the bytes given."""
        for name, expected in places.items():
            task_id = globals()[name]
            self.assertEqual(self.path(task_id).read_bytes(), expected, name)
            self.assertEqual(self.held(task_id), expected, name)

    def outbox(self):
        box = ledger_client.Outbox(self.state / "outbox")
        return len(box.names()), len(box.parked())

    def clear_parked(self):
        """What an operator does once the parked requests have been looked at."""
        box = ledger_client.Outbox(self.state / "outbox")
        for name in box.parked():
            (box.parked_dir / name).unlink()

    def forget(self, task_id):
        """The service no longer has the task."""
        self.store.connection.execute("DELETE FROM items WHERE pk || sk || body LIKE ?", (f"%{task_id}%",))
        self.assertIsNone(self.held(task_id))

    # --- the tool and tasks.py ---

    def run_tool(self, *argv):
        """(exit code, the report or None, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main([*argv, *(["--pace", "0"] if argv[0] in ("--apply", "--rollback") else [])])
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def apply(self, *argv):
        code, report, err = self.run_tool("--apply", *argv)
        self.assertEqual((code, report and report["stopped"]), (0, None), (report, err))
        return report

    def reported(self, task_id):
        done = subprocess.run([sys.executable, str(HERE / "tasks.py"), "reported", task_id, "--owner", OWNER,
                               "--note", "told the owner"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)

    def killed_at(self, target, name, after, *argv):
        """Run the tool in a child that ends without any cleanup before (or after) its first call of target.name."""
        child = os.fork()
        if child == 0:
            code = 70
            try:
                original = getattr(target, name)

                def ending(*args, **options):
                    if after:
                        original(*args, **options)
                    os._exit(9)
                setattr(target, name, ending)
                self.run_tool(*argv)
            finally:
                os._exit(code)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 9, "the step was not reached")


class PlanTests(ToolCase):
    def test_plan_writes_nothing(self):
        def tree():
            return {str(path): (path.lstat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                    for path in self.base.rglob("*")}
        before = tree()
        code, report, _err = self.run_tool("--plan")
        self.assertEqual((code, report["ready"], report["live"]), (0, 2, 1))
        self.assertEqual(tree(), before)
        self.assertEqual(self.asked, [])

    def test_a_config_without_the_dual_backend_is_refused(self):
        config = json.loads(self.config.read_text())
        self.config.write_text(json.dumps({**config, "backend": "files"}))
        self.assertEqual(self.run_tool("--apply")[0], 2)
        self.assertEqual(self.files(), self.old)


class ApplyTests(ToolCase):
    def test_apply_skips_live_tasks(self):
        report = self.apply()
        self.assertEqual((report["moved"], report["live"], report["left"]), (2, 1, {}))
        self.assert_at(DONE=self.new[DONE], MIXED=self.new[MIXED], LIVE_TASK=self.old[LIVE_TASK],
                       CLEAN=self.old[CLEAN])
        self.assertEqual(self.outbox(), (0, 0))
        asked = len(self.asked)
        self.assertEqual(self.apply()["moved"], 0)       # a second run finds nothing left to do
        self.assertEqual(self.asked[asked:], [])

    def test_the_limit_bounds_a_run_and_takes_a_task_with_both_places_first(self):
        large = [self.task_at(place, "e" * 16, "accepted") for place in (OLD, NEW)]
        self.add("e" * 16, *({**task, "acceptance": ["a" * 9000]} for task in large))
        ledger_import.import_ledger(self.root, self.store)
        self.assertEqual(self.apply("--limit", "1")["moved"], 1)
        self.assert_at(DONE=self.old[DONE], MIXED=self.new[MIXED])

    def test_the_backup_is_verified_before_the_save(self):
        saved, save, read = [], ledger_store.FileStore.save_task, Path.read_bytes
        backups = self.state / "repath"

        def observed(store, task):
            found = [path.read_bytes() for path in backups.glob(f"*/{task['id']}.json")]
            saved.append((task["id"], found, {path.stat().st_mode & 0o777 for path in backups.glob("*/*")}))
            return save(store, task)

        def damaged(path):
            data = read(path)
            return data[:-2] if backups in path.parents else data
        with mock.patch.object(ledger_store.FileStore, "save_task", observed):
            with mock.patch.object(Path, "read_bytes", damaged):       # the disk gives other bytes back
                self.assertEqual(self.run_tool("--apply")[0], 2)
            self.assertEqual((saved, self.files()), ([], self.old))
            self.apply("--limit", "1")
        self.assertEqual(saved, [(MIXED, [self.old[MIXED]] * len(saved[0][1]), {0o600})])
        self.assertTrue(saved[0][1])

    def test_a_task_the_service_lacks_is_sent_whole(self):
        self.forget(DONE)
        self.apply()
        self.assert_at(DONE=self.new[DONE], MIXED=self.new[MIXED])

    def test_a_diverged_task_is_left_alone(self):
        other = json.loads(self.old[DONE])
        other["topic"] += " (changed by hand)"
        self.path(DONE).write_bytes(model.render_task(other))
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report["moved"], report["left"]), (1, 1, {"diverged": [DONE]}))
        self.assertEqual(self.path(DONE).read_bytes(), model.render_task(other))
        self.assertEqual(self.held(DONE), self.old[DONE])
        self.assertEqual(self.outbox(), (0, 0))

    def test_a_task_the_kernel_cannot_take_whole_is_left_alone(self):
        # Two attempts in one pane: the kernel's plan for a new task writes the pane's row twice, and the store takes
        # each row once. Sent, the request would be parked and stop every later run.
        task_id = "f" * 16
        old, new = self.task_at(OLD, task_id, "accepted"), self.task_at(NEW, task_id, "accepted")
        for task in (old, new):
            task["attempts"].append({**task["attempts"][0], "number": 2})
        self.add(task_id, old, new)
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report["moved"], report["stopped"], self.outbox()), (1, 2, None, (0, 0)))
        self.assertEqual([(reason.split(":")[0], tasks) for reason, tasks in report["left"].items()],
                         [("refused by the kernel", [task_id])])
        self.assertEqual(self.path(task_id).read_bytes(), self.old[task_id])

    def test_a_task_with_a_queued_or_parked_request_is_left_alone(self):
        # The file and the service agree, so only the entry itself tells that a write of the task is on its way.
        shutil.rmtree(self.root / MIXED)
        box = ledger_client.Outbox(self.state / "outbox")
        name = box.put({"v": 1, "request_id": "m6-late", "task_id": DONE, "function": "control", "op": "submit",
                        "arguments": {}})
        for where in ("queued", "parked"):
            with self.subTest(where=where):
                if where == "parked":
                    box.park(name, "Rejected: history is append-only")
                self.assertEqual(self.run_tool("--plan")[1]["left"], {"outbox": [DONE]})
                code, report, _err = self.run_tool("--apply")
                self.assertEqual((code, report["moved"], report["left"]), (1, 0, {"outbox": [DONE]}))
                self.assertEqual((self.path(DONE).read_bytes(), self.held(DONE)), (self.old[DONE], self.old[DONE]))
        (box.parked_dir / name).unlink()
        self.assertEqual(self.apply()["moved"], 1)      # without the entry the same task is rewritten

    def test_a_task_over_the_transaction_limit_is_left_alone(self):
        # Each check is an index item that names its file. With HEAD, the event, the request, the feed item and the
        # row of the unreported task, 96 checks make 101 operations and 95 make 100, the limit of one transaction.
        for task_id, count in (("e" * 16, 96), ("f" * 16, 95)):
            pair = []
            for place in (OLD, NEW):
                task = self.task_at(place, task_id, "accepted")
                check = task["attempts"][0]["checks"][0]
                task["attempts"][0]["checks"] = [{**check, "id": f"{number:012x}"} for number in range(count)]
                pair.append(task)
            self.add(task_id, *pair)
        ledger_import.import_ledger(self.root, self.store)
        wide, fits = "e" * 16, "f" * 16
        before, after = json.loads(self.old[wide]), json.loads(self.new[wide])
        with self.assertRaises(TooLarge):      # what the service would meet
            LocalLedger(self.store).submit(Command("repath", wide, "repath-wide", OWNER, payload={
                "home": str(self.home), "direction": "forward", "skip": [], "after_sha256": model.task_digest(after),
                "before_sha256": model.task_digest(before)}))
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report["moved"], report["left"]), (1, 3, {"too many items": [wide]}))
        self.assertEqual((self.path(wide).read_bytes(), self.held(wide)), (self.old[wide], self.old[wide]))
        self.assertEqual((self.path(fits).read_bytes(), self.held(fits)), (self.new[fits], self.new[fits]))

    def test_a_concurrent_reported_keeps_both_changes(self):
        ran = []

        def before_the_save(body):     # the tool has read the file and asks the service for the record
            if body["task_id"] == DONE and DONE not in ran:
                ran.append(DONE)
                self.reported(DONE)
        self.answers["record"] = before_the_save
        drain = ledger_client.drain

        def after_the_save(*args, **options):     # the file is saved, and the request is queued but not sent
            if MIXED not in ran and self.path(MIXED).read_bytes() == self.new[MIXED]:
                ran.append(MIXED)
                self.reported(MIXED)
            return drain(*args, **options)
        with mock.patch.object(ledger_client, "drain", after_the_save):
            self.assertEqual(self.apply()["moved"], 2)
        self.assertEqual(sorted(ran), [DONE, MIXED])
        self.assert_both_changes(*ran)

    def assert_both_changes(self, *task_ids):
        for task_id in task_ids:
            task, expected = json.loads(self.path(task_id).read_bytes()), json.loads(self.new[task_id])
            self.assertEqual((task["topic"], task["attempts"], task["history"][:2]),
                             (expected["topic"], expected["attempts"], expected["history"]))
            self.assertEqual((task["report_pending"], task["last_report"]["note"]), (False, "told the owner"))
            self.assertEqual(self.held(task_id), self.path(task_id).read_bytes())
        self.assertEqual(self.outbox(), (0, 0))

    def test_a_reported_that_takes_the_lock_first_is_kept(self):
        # The tool has read the file and the record, and another command gets the ledger lock before it.
        ran, lock = [], ledger_store.FileStore.lock

        def after_another(store):
            if not ran:
                ran.append(MIXED)
                self.reported(MIXED)
            return lock(store)
        with mock.patch.object(ledger_store.FileStore, "lock", after_another):
            self.assertEqual(self.apply()["moved"], 2)
        self.assert_both_changes(MIXED)

    def test_a_run_is_refused_unless_both_places_are_the_ledger(self):
        # A rewritten path must lead to the file that the old one led to, and so must a restored one.
        run = self.apply("--limit", "1")["run"]
        old_place, files, moved = self.home / OLD[1:], self.files(), self.base / "moved"

        def another_ledger():      # both places are one directory, but the ledger in use is not that one
            self.root.rename(moved)
            self.root.mkdir(mode=0o700)
            old_place.symlink_to("deskstack/ledger")
            self.config.write_text(json.dumps({**json.loads(self.config.read_text()), "ledger_root": str(moved)}))
            os.environ["COS_STATE_DIR"] = str(moved)
        for case, change in {"no old place": old_place.unlink, "another ledger": another_ledger}.items():
            change()
            for argv in (("--apply",), ("--rollback", run)):
                with self.subTest(case=case, argv=argv[0]):
                    asked = len(self.asked)
                    code, report, err = self.run_tool(*argv)
                    self.assertEqual((code, report), (2, None))
                    self.assertIn("same directory", err)
                    self.assertEqual(self.asked[asked:], [])
        self.assertEqual({task_id: (moved / task_id / "task.json").read_bytes() for task_id in files}, files)

    def test_apply_refuses_while_the_import_timer_is_active(self):
        for unit, state in (("cos-ledger-import.timer", "active"), ("cos-ledger-import.service", "activating"),
                            ("cos-ledger-import.timer", "")):     # no answer is no proof that it is stopped
            with self.subTest(unit=unit, state=state):
                self.units.write_text(f"{unit} {state or ' '}\n")
                code, _report, err = self.run_tool("--apply")
                self.assertEqual(code, 2)
                self.assertIn(unit, err)
                self.assertEqual((self.files(), self.asked), (self.old, []))
        self.units.write_text("cos-ledger-import.timer inactive\n")
        self.apply()

    def test_the_import_manifest_names_the_new_bytes(self):
        def manifest():
            return ledger_import.Manifest(self.state / "import-manifest.json", URLS["control"])
        first = manifest()
        first.record_imported(DONE, sha(self.old[DONE]))
        first.record_imported(MIXED, "0" * 64)      # imported from other bytes: still to be reported as changed
        run = self.apply()["run"]
        self.assertEqual(manifest().done(DONE, sha(self.new[DONE])), "imported")
        self.assertEqual(manifest().imported[MIXED], "0" * 64)
        self.assertEqual(self.run_tool("--rollback", run)[0], 0)
        self.assertEqual(manifest().done(DONE, sha(self.old[DONE])), "imported")

    def test_a_service_without_repath_stops_before_the_first_save(self):
        self.answers["repath"] = lambda _body: lambda_handler.response(
            422, {"error": "rejected", "detail": "unknown command: 'repath'"})
        code, _report, err = self.run_tool("--apply")
        self.assertEqual(code, 2)
        self.assertIn("repath", err)
        self.assertEqual((self.files(), self.outbox()), (self.old, (0, 0)))

    def test_a_service_that_goes_away_stops_the_run_and_the_next_one_goes_on(self):
        asked = []

        def fails_the_second(_body):      # the first repath is the question whether the service knows it
            asked.append(1)
            return lambda_handler.response(503, {"error": "unavailable", "kind": "throttled"}) \
                if len(asked) == 2 else None
        self.answers["repath"] = fails_the_second
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report["moved"]), (2, 0))
        self.assertIn("throttled", report["stopped"])
        self.assertEqual(sum(new == self.new[task_id] != self.old[task_id]
                             for task_id, new in self.files().items()), 1)
        self.assertEqual(self.outbox(), (1, 0))
        ledger_client.Breaker(self.state / "breaker.json").reset()      # its 60 seconds are over
        self.assertEqual(len(self.apply()["finished"]), 1)
        self.assert_at(DONE=self.new[DONE], MIXED=self.new[MIXED])

    def test_a_full_disk_stops_the_run_with_its_report(self):
        save = ledger_store.FileStore.save_task

        def full(store, task):
            if task["id"] == DONE:
                raise OSError(28, "No space left on device")
            return save(store, task)
        with mock.patch.object(ledger_store.FileStore, "save_task", full):
            code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report and report["moved"]), (2, 1))
        self.assertIn("No space left", report["stopped"])
        self.assert_at(DONE=self.old[DONE], MIXED=self.new[MIXED])
        self.apply()
        self.assert_at(DONE=self.new[DONE], MIXED=self.new[MIXED])

    def test_a_refused_request_stops_the_run(self):
        asked = []

        def refuses_the_second(_body):
            asked.append(1)
            return lambda_handler.response(422, {"error": "rejected", "detail": "no"}) if len(asked) == 2 else None
        self.answers["repath"] = refuses_the_second
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report["moved"], self.outbox()), (2, 0, (0, 1)))
        self.assertIn("parked", report["stopped"])


class KillTests(ToolCase):
    STEPS = {      # what the run was about to do, or had just done, when it was killed
        "before the lock": (ledger_store.FileStore, "lock", False),
        "before the save": (ledger_store.FileStore, "save_task", False),
        "after the save": (ledger_store.FileStore, "save_task", True),
        "after the request was queued": (ledger_client.Outbox, "put", True),
        "after the request was sent": (ledger_client, "drain", True),
        "after the import manifest was changed": (ledger_import.Manifest, "record_imported", True),
    }

    def runs(self):
        return sorted(path.name for path in (self.state / "repath").iterdir() if path.is_dir())

    def test_a_kill_at_each_step_is_completed_by_a_second_run(self):
        for step, (target, name, after) in self.STEPS.items():
            with self.subTest(step=step):
                self.setUp()
                manifest = ledger_import.Manifest(self.state / "import-manifest.json", URLS["control"])
                for task_id in (DONE, MIXED):
                    manifest.record_imported(task_id, sha(self.old[task_id]))
                self.killed_at(target, name, after, "--apply")
                self.apply()
                self.assert_at(DONE=self.new[DONE], MIXED=self.new[MIXED])
                self.assertEqual(self.outbox(), (0, 0))
                manifest = ledger_import.Manifest(self.state / "import-manifest.json", URLS["control"])
                self.assertEqual([manifest.imported[task_id] for task_id in (DONE, MIXED)],
                                 [sha(self.new[task_id]) for task_id in (DONE, MIXED)])
                for run in self.runs():      # and every task can go back, whichever run moved it
                    self.assertEqual(self.run_tool("--verify", run)[0], 0)
                    self.assertEqual(self.run_tool("--rollback", run)[0], 0)
                self.assert_at(DONE=self.old[DONE], MIXED=self.old[MIXED])

    def test_a_rollback_killed_at_each_step_is_completed_by_a_second_one(self):
        for step, (target, name, after) in self.STEPS.items():
            with self.subTest(step=step):
                self.setUp()
                manifest = ledger_import.Manifest(self.state / "import-manifest.json", URLS["control"])
                manifest.record_imported(DONE, sha(self.old[DONE]))
                manifest.record_imported(MIXED, sha(self.old[MIXED]))
                run = self.apply()["run"]
                self.killed_at(target, name, after, "--rollback", run)
                code, report, err = self.run_tool("--rollback", run)
                self.assertEqual(code, 0, (report, err))
                self.assert_at(DONE=self.old[DONE], MIXED=self.old[MIXED])
                self.assertEqual(self.outbox(), (0, 0))

    def split(self, *argv):
        """Kill a run of argv between the save and the request, and save the task again. The service cannot take that
        write, because it lacks the rewrite before it. Returns the bytes of the file."""
        self.killed_at(ledger_store.FileStore, "save_task", True, *argv)
        self.reported(DONE)
        self.assertEqual(self.outbox(), (0, 1))
        return self.path(DONE).read_bytes()

    def test_a_write_after_a_kill_before_the_request_is_healed_once_its_parked_request_is_gone(self):
        for back in (False, True):
            with self.subTest(back=back):
                self.setUp()
                shutil.rmtree(self.root / MIXED)
                argv = ("--rollback", self.apply()["run"]) if back else ("--apply",)
                held = self.held(DONE)
                saved = self.split(*argv)
                code, report, _err = self.run_tool(*argv)
                self.assertEqual((code, report["unfinished"], self.outbox()), (1, [DONE], (0, 1)))
                self.assertEqual((self.path(DONE).read_bytes(), self.held(DONE)), (saved, held))
                self.clear_parked()
                code, report, err = self.run_tool(*argv)
                self.assertEqual((code, report and report["finished"]), (0, [DONE]), (report, err))
                self.assert_at(DONE=saved)
                self.assertEqual(self.outbox(), (0, 0))
                self.assertEqual(self.run_tool(*argv)[1]["finished"], [])
                self.reported(DONE)      # and the next write reaches the service as usual
                self.assert_at(DONE=self.path(DONE).read_bytes())

    def test_a_kill_while_a_split_task_is_healed_is_completed_by_the_next_run(self):
        for step, (target, name) in {"between the two requests": (ledger_client.Outbox, "put"),
                                     "after they were sent": (ledger_client, "drain")}.items():
            with self.subTest(step=step):
                self.setUp()
                shutil.rmtree(self.root / MIXED)
                saved = self.split("--apply")
                self.clear_parked()
                self.killed_at(target, name, True, "--apply")
                self.assertEqual(self.apply()["finished"], [DONE])
                self.assert_at(DONE=saved)
                self.assertEqual(self.outbox(), (0, 0))

    def test_a_split_task_the_service_lacks_is_sent_whole(self):
        shutil.rmtree(self.root / MIXED)
        saved = self.split("--apply")
        self.clear_parked()
        self.forget(DONE)
        self.assertEqual(self.apply()["finished"], [DONE])
        self.assert_at(DONE=saved)

    def test_a_split_task_whose_history_does_not_go_on_from_the_rewrite_is_left(self):
        shutil.rmtree(self.root / MIXED)
        saved = json.loads(self.split("--apply"))
        self.clear_parked()
        saved["history"][0]["note"] = "Changed by hand"
        self.path(DONE).write_bytes(model.render_task(saved))
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, report["unfinished"], report["stopped"]), (1, [DONE], None))
        self.assertEqual((self.held(DONE), self.outbox()), (self.old[DONE], (0, 0)))

    def test_a_task_that_is_gone_is_reported_and_the_others_go_on(self):
        self.killed_at(ledger_store.FileStore, "save_task", True, "--apply")
        gone = next(task_id for task_id in (DONE, MIXED) if self.path(task_id).read_bytes() == self.new[task_id])
        shutil.rmtree(self.root / gone)
        code, report, err = self.run_tool("--apply")
        self.assertEqual((code, report and report["unfinished"], report and report["moved"]), (1, [gone], 1), err)
        self.assertIsNone(report["stopped"])


class RollbackTests(ToolCase):
    def test_rollback_restores_files_and_service(self):
        run = self.apply()["run"]
        code, report, err = self.run_tool("--rollback", run)
        self.assertEqual((code, report["moved"]), (0, 2), err)
        for task_id, old in self.old.items():
            self.assertEqual((self.path(task_id).read_bytes(), self.held(task_id)), (old, old))
        self.assertEqual(self.outbox(), (0, 0))
        self.assertEqual(self.run_tool("--rollback", run)[1]["moved"], 0)      # again: nothing left to do
        self.apply()
        self.assert_at(DONE=self.new[DONE], MIXED=self.new[MIXED])

    def test_rollback_leaves_a_task_saved_since(self):
        run = self.apply()["run"]
        self.reported(DONE)
        saved = self.path(DONE).read_bytes()
        code, report, _err = self.run_tool("--rollback", run)
        self.assertEqual((code, report["moved"], report["left"]), (1, 1, {"saved since": [DONE]}))
        self.assert_at(DONE=saved, MIXED=self.old[MIXED])

    def refused(self):
        """The ID of a run whose rewrite of DONE the service refused; the file holds the new bytes."""
        shutil.rmtree(self.root / MIXED)

        def refuses_a_change(body):
            payload = body["command"]["payload"]
            return lambda_handler.response(422, {"error": "rejected", "detail": "no"}) \
                if payload["before_sha256"] != payload["after_sha256"] else None
        self.answers["repath"] = refuses_a_change
        code, report, _err = self.run_tool("--apply")
        self.assertEqual((code, self.outbox(), self.path(DONE).read_bytes()), (2, (0, 1), self.new[DONE]))
        # From here on the service does not know the command at all, as after a deploy of an older version.
        self.answers["repath"] = lambda _body: lambda_handler.response(
            422, {"error": "rejected", "detail": "unknown command: 'repath'"})
        return report["run"]

    def test_rollback_restores_a_refused_rewrite(self):
        for lacking in (False, True):
            with self.subTest(lacking=lacking):
                self.setUp()
                run = self.refused()
                code, report, _err = self.run_tool("--rollback", run)      # its request could still be put back
                self.assertEqual((code, self.path(DONE).read_bytes()), (2, self.new[DONE]))
                self.clear_parked()
                if lacking:
                    self.forget(DONE)
                code, report, err = self.run_tool("--rollback", run)
                self.assertEqual((code, report and report["restored"]), (0, [DONE]), (report, err))
                self.assertEqual(self.path(DONE).read_bytes(), self.old[DONE])
                self.assertEqual((self.held(DONE), self.outbox()), (None if lacking else self.old[DONE], (0, 0)))
                del self.answers["repath"]
                self.assertEqual(self.apply()["moved"], 1)
                self.assert_at(DONE=self.new[DONE])

    def test_rollback_keeps_a_write_made_after_a_refused_rewrite(self):
        run = self.refused()
        self.reported(DONE)
        saved = self.path(DONE).read_bytes()
        self.clear_parked()
        del self.answers["repath"]
        self.run_tool("--rollback", run)
        self.assert_at(DONE=saved)

    def test_rollback_and_verify_name_a_task_that_is_gone(self):
        run = self.apply()["run"]
        shutil.rmtree(self.root / DONE)
        code, report, err = self.run_tool("--verify", run)
        self.assertEqual((code, report and list(report["failed"])), (1, [DONE]), err)
        code, report, err = self.run_tool("--rollback", run)
        self.assertEqual((code, report and report["left"]), (1, {"missing": [DONE]}), err)
        self.assert_at(MIXED=self.old[MIXED])

    def test_an_unknown_run_is_refused(self):
        for run in ("20261223T000000Z-0000", "../outbox"):
            for action in ("--rollback", "--verify"):
                self.assertEqual(self.run_tool(action, run)[0], 2)


class VerifyTests(ToolCase):
    def test_verify_passes_a_finished_run_and_names_a_task_that_cannot_go_back(self):
        run = self.apply()["run"]
        code, report, _err = self.run_tool("--verify", run)
        self.assertEqual((code, report["tasks"], report["failed"]), (0, 2, {}))
        self.assertEqual(report["proven_files"], 1)      # check.txt of DONE; MIXED named its own at the new place
        self.assertEqual(report["remaining"], {"finished": 0, "live": 1})
        backup = self.state / "repath" / run / f"{DONE}.json"
        backup.write_bytes(backup.read_bytes().replace(b"Task created", b"Task Created"))
        code, report, _err = self.run_tool("--verify", run)
        self.assertEqual((code, list(report["failed"])), (1, [DONE]))

    def test_verify_names_a_task_saved_since(self):
        run = self.apply()["run"]
        self.reported(DONE)
        code, report, _err = self.run_tool("--verify", run)
        self.assertEqual((code, report["saved_since"]), (0, [DONE]))

    def test_a_rewritten_path_must_lead_to_the_file_the_record_proves(self):
        before, after = json.loads(self.old[DONE]), json.loads(self.new[DONE])
        self.assertEqual(tool.proven_files(before, after), (1, []))
        astray = json.loads(self.new[DONE].replace(b"/check.txt", b"/other.txt"))
        self.assertEqual(tool.proven_files(before, astray), (1, [f"{self.home}{NEW}/{DONE}/other.txt"]))


if __name__ == "__main__":
    unittest.main()
