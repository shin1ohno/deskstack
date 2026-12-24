"""reconcile-scan.py classifies drifted ledger tasks without touching the ledger."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("reconcile_scan", HERE / "reconcile-scan.py")
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


def task(tid, state, prs=(), age_hours=1):
    return {"id": tid, "state": state, "topic": f"topic {tid}",
            "pr": [{"url": u} for u in prs],
            "updated_at": (NOW - timedelta(hours=age_hours)).isoformat()}


class ScanTest(unittest.TestCase):
    def classes(self, tasks, states):
        found = rs.scan(tasks, lambda u: states[u], NOW, 72)
        return sorted((f["task"], f["class"]) for f in found)

    def test_merged_pr_on_needs_user_is_reported(self):
        self.assertEqual(self.classes([task("a", "needs-user", ["u1", "u2"])],
                                      {"u1": "MERGED", "u2": "MERGED"}), [("a", "merged-pr")])

    def test_one_open_pr_keeps_task_quiet(self):
        self.assertEqual(self.classes([task("a", "reviewing", ["u1", "u2"])],
                                      {"u1": "MERGED", "u2": "OPEN"}), [])

    def test_unknown_pr_state_is_not_merged(self):
        self.assertEqual(self.classes([task("a", "needs-user", ["u1"])], {"u1": None}), [])

    def test_task_without_pr_is_not_merged_pr(self):
        self.assertEqual(self.classes([task("a", "needs-user")], {}), [])

    def test_stale_needs_user_only_past_threshold(self):
        tasks = [task("old", "needs-user", age_hours=73), task("new", "needs-user", age_hours=71),
                 task("running", "running", age_hours=500)]
        self.assertEqual(self.classes(tasks, {}), [("old", "stale")])

    def test_terminal_tasks_are_skipped(self):
        self.assertEqual(self.classes([task("a", "accepted", ["u1"], 900),
                                       task("b", "cancelled", ["u1"], 900)], {"u1": "MERGED"}), [])


class RetirementFindingTest(unittest.TestCase):
    """T41-T42: with an hc --owner, the scan reads `tasks.py retirable` (plan 87a217115737471b)."""

    def setUp(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        import test_retirable
        self.json, self.fixture = json, test_retirable
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = world = test_retirable.World(tmp.name)
        for address in ("t3j", "t4t"):
            world.controller(address)
        world.controller("t45", state="finished")
        self.calls = []
        patcher = patch.object(rs, "run_json", self.fake_ledger)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"COS_STATE_DIR": str(world.v1)})
        env.start()
        self.addCleanup(env.stop)

    def fake_ledger(self, *args):
        """linear-audit answers empty; retirable is the real classifier over the fixture world."""
        self.calls.append(args)
        if args[0] == "linear-audit":
            return {"tasks": [], "parents": []}
        self.assertEqual(args[:2], ("retirable", "--owner"))
        self.assertEqual(args[3:], ("--hc-session", "default"))
        return self.world.report(args[2])

    def findings(self, owner="hc:default#t4t"):
        with self.world.patched():
            self.assertEqual(rs.main(["--owner", owner] if owner else []), 0)
        return self.json.loads((self.world.v1 / "reconcile-report.json").read_text())["findings"]

    def test_t41_accepted_task_with_a_live_worker_is_retirement_due(self):
        task = self.world.worker("t60", "accepted", "hc:default#t4t")
        self.world.worker("t61", "accepted", "hc:default#t4t", status="working")
        found = [f for f in self.findings() if f["class"] == "retirement-due"]
        self.assertEqual(found, [{"class": "retirement-due", "address": "t60", "terminal_class": "retire-now",
                                  "task": task, "state": "accepted",
                                  "command": self.fixture.retire_command(task, "hc:default#t4t", "t60")}])
        self.assertEqual(self.findings(owner=None), [])
        self.assertNotIn("retirable", [call[0] for call in self.calls[2:]])

    def test_t42_worker_in_another_root_whose_owner_is_gone_is_an_orphan_worker(self):
        task = self.world.worker("t4r", "accepted", "hc:default#t45", root=self.world.v2)
        found = [f for f in self.findings("hc:default#t3j") if f["class"] == "orphan-worker"]
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["address"], found[0]["task"], found[0]["root"], found[0]["owner_state"]),
                         ("t4r", task, str(self.world.v2), "finished"))
        self.assertIn("takeover.py --from hc:default#t45 --to hc:default#t3j --include-retirement-due",
                      found[0]["command"])

    def test_t42_old_outside_open_workers_and_hc_errors(self):
        self.world.outside("t56", "t4t")
        self.world.hc.terminals["t56"]["status_ms"] = int(NOW.timestamp() * 1000) - 7 * 3600 * 1000
        self.world.outside("t57", "t4t", name="cos-cosfix-1208")
        self.world.hc.terminals["t57"]["status_ms"] = int(NOW.timestamp() * 1000) - 5 * 3600 * 1000
        with patch_now(rs, NOW):
            found = [f for f in self.findings() if f["class"] == "outside-open"]
        self.assertEqual([(f["address"], f["age_hours"]) for f in found], [("t56", 7)])
        self.assertIn("hc label t56 cos.outcome=accepted", found[0]["command"])
        self.world.hc.fail = "ls"
        report = self.findings()
        self.assertEqual(report, [])
        self.assertIn("injected", self.json.loads((self.world.v1 / "reconcile-report.json").read_text())
                      ["retirement_error"])


class FailingCommandTest(unittest.TestCase):
    """A command that fails or hangs costs its own findings, and the report names it."""

    OWNER = "/socket#w1:p1"   # not an hc owner: the scan runs linear-audit and no retirable

    def setUp(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        self.json = json
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / "state"
        (self.base / "bin").mkdir()
        for index, prs in enumerate((["https://github.com/o/r/pull/1"], ["https://github.com/o/r/pull/2"],
                                     ["https://github.com/o/r/pull/3"])):
            tid = str(index) * 16
            (self.state / tid).mkdir(parents=True)
            (self.state / tid / "task.json").write_text(json.dumps(task(tid, "reviewing", prs)))
        env = patch.dict(os.environ, {"COS_STATE_DIR": str(self.state),
                                      "COS_LEDGER_CONFIG": str(self.base / "no-client-config.json"),
                                      "PATH": str(self.base / "bin") + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)
        self.patch = patch
        self.program("gh", 'case "$3" in */1) echo "no such host" >&2; exit 1;; */2) exec sleep 30;; esac; echo MERGED')

    def program(self, name, script):
        path = self.base / "bin" / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    def tasks_py(self, source):
        path = self.base / "tasks.py"
        path.write_text(source)
        return self.patch.object(rs, "TASKS", path)

    def report(self, *args):
        self.assertEqual(rs.main(list(args)), 0)
        return self.json.loads((self.state / "reconcile-report.json").read_text())

    def test_one_failed_and_one_hung_gh_call_leave_the_other_findings(self):
        with self.patch.object(rs, "GH_TIMEOUT", 0.5):
            report = self.report()
        self.assertEqual([(f["task"], f["class"]) for f in report["findings"]], [("2" * 16, "merged-pr")])
        self.assertEqual([error["what"] for error in report["errors"]],
                         ["gh pr view https://github.com/o/r/pull/1", "gh pr view https://github.com/o/r/pull/2"])
        self.assertIn("no such host", report["errors"][0]["error"])
        self.assertIn("TimeoutExpired", report["errors"][1]["error"])

    def test_a_failed_or_hung_linear_audit_leaves_the_other_findings(self):
        for source, expected in (("import sys; sys.exit('ledger lock busy')", "ledger lock busy"),
                                 ("print('not json')", "JSONDecodeError"),
                                 ("import time; time.sleep(30)", "TimeoutExpired")):
            with self.subTest(expected=expected), self.tasks_py(source), \
                    self.patch.object(rs, "GH_TIMEOUT", 0.5), self.patch.object(rs, "TASKS_TIMEOUT", 1):
                report = self.report("--owner", self.OWNER)
                self.assertEqual([f["class"] for f in report["findings"]], ["merged-pr"])
                self.assertEqual(report["errors"][-1]["what"], "tasks.py linear-audit")
                self.assertIn(expected, report["errors"][-1]["error"])

    def test_a_scan_without_a_failure_reports_no_error(self):
        self.program("gh", "echo OPEN")
        with self.tasks_py("print('{\"tasks\": [], \"parents\": []}')"):
            self.assertEqual(self.report("--owner", self.OWNER)["errors"], [])


def patch_now(module, now):
    """Freeze the scan clock: reconcile-scan reads datetime.now(timezone.utc)."""
    from unittest.mock import patch

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)
    return patch.object(module, "datetime", Frozen)


if __name__ == "__main__":
    unittest.main()
