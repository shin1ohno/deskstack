"""New attempts get a work root outside the ledger; attempts recorded before it keep working."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import placement
import test_envelopes as envelope_fixtures
import test_tasks as task_fixtures


class NewAttemptWorkRootTest(unittest.TestCase):
    setUp = task_fixtures.TasksTest.setUp
    call = task_fixtures.TasksTest.call

    def state(self):
        return Path(self.env["COS_STATE_DIR"]).resolve()

    def reserve(self, ok=True):
        return self.call("attempt", self.task, "--profile", "dev", "--kind", "codex",
                         "--model", "default", "--reason", "Task fit", ok=ok)

    def test_default_root_is_under_home_and_outside_the_ledger(self):
        attempt = self.reserve()["attempt"]
        expected = Path(self.env["HOME"]).resolve() / ".local/share/cos-work" / self.task / "1"
        context = attempt["execution_context"]
        self.assertEqual(context["work_root"], str(expected))
        self.assertIn(str(expected), context["artifact_roots"])
        self.assertFalse(expected.is_relative_to(self.state()))
        # Only the path is recorded; the worker creates the directory.
        self.assertFalse(expected.exists())

    def test_override_sets_the_root(self):
        base = Path(self.tmp.name).resolve() / "scratch-root"
        self.env["COS_WORK_ROOT"] = str(base)
        attempt = self.reserve()["attempt"]
        self.assertEqual(attempt["execution_context"]["work_root"], str(base / self.task / "1"))
        shown = self.call("show", self.task)["task"]["attempts"][-1]["execution_context"]
        self.assertEqual(shown["work_root"], str(base / self.task / "1"))

    def test_override_inside_the_ledger_is_refused_except_the_rollback_layout(self):
        self.env["COS_WORK_ROOT"] = str(self.state() / "worktrees")
        refused = self.reserve(ok=False)
        self.assertIn("outside the ledger", json.dumps(refused))
        self.assertEqual(self.call("show", self.task)["task"]["attempts"], [])
        self.env["COS_WORK_ROOT"] = str(self.state())  # rollback: back inside the task directory
        attempt = self.reserve()["attempt"]
        self.assertEqual(attempt["execution_context"]["work_root"],
                         str(self.state() / self.task / "1"))

    def test_symlinked_work_area_is_refused(self):
        base = Path(self.tmp.name).resolve() / "scratch-root"
        base.mkdir()
        (base / self.task).symlink_to(Path(self.tmp.name).resolve())
        self.env["COS_WORK_ROOT"] = str(base)
        self.assertIn("not a plain directory", json.dumps(self.reserve(ok=False)))

    def test_worker_environment_names_the_root(self):
        base = Path(self.tmp.name).resolve() / "scratch-root"
        self.env["COS_WORK_ROOT"] = str(base)
        attempt = self.reserve()["attempt"]
        task = self.call("show", self.task)["task"]
        recipe = {"env_set": {"COS_WORK_DIR": "/elsewhere"}, "env_unset": []}
        env = placement.sanitized(recipe, task, attempt, self.state())["env_set"]
        self.assertEqual(env["COS_WORK_DIR"], str(base / self.task / "1"))


class WorkRootEvidenceTest(unittest.TestCase):
    """check and receive accept files in the attempt's work root, and only there."""
    setUp = envelope_fixtures.EnvelopeTest.setUp
    call = envelope_fixtures.EnvelopeTest.call
    mutate = envelope_fixtures.EnvelopeTest.mutate
    start = envelope_fixtures.EnvelopeTest.start
    envelope = envelope_fixtures.EnvelopeTest.envelope

    def record_work_root(self, work):
        path = self.directory / "task.json"
        task = json.loads(path.read_text())
        task["attempts"][-1]["execution_context"]["work_root"] = str(work)
        path.write_text(json.dumps(task))

    def work_file(self, work):
        work.mkdir(parents=True)
        artifact = work / "report.md"
        artifact.write_text("evidence written in the work root\n")
        return artifact

    def test_new_attempt_accepts_check_and_artifact_in_its_work_root(self):
        self.start()
        work = self.root / "cos-work" / self.task / "1"
        self.record_work_root(work)
        artifact = self.work_file(work)
        checked = self.mutate("check", "--file", str(artifact), "--exit-status", "0",
                              "--note", "work-root evidence")
        self.assertEqual(checked["check"]["file"], str(artifact))
        self.mutate("receive", "--file", str(self.envelope(artifacts=[str(artifact)])))
        self.assertEqual(self.call("show", self.task)["task"]["state"], "reviewing")

    def test_old_attempt_keeps_its_roots_and_refuses_the_work_root(self):
        self.start()  # a historical attempt: no work root recorded
        artifact = self.work_file(self.root / "cos-work" / self.task / "1")
        refused = self.mutate("check", "--file", str(artifact), "--exit-status", "0",
                              "--note", "outside", ok=False)
        self.assertIn("inside the task or checkout", json.dumps(refused))
        self.mutate("check", "--file", str(self.evidence), "--exit-status", "0", "--note", "inside")
        self.mutate("receive", "--file", str(self.envelope()))
        self.assertEqual(self.call("show", self.task)["task"]["state"], "reviewing")


if __name__ == "__main__":
    unittest.main()
