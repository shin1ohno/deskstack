"""Verify conditional controller check relaxation for read-only review tasks."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest

import placement
from test_quota import legacy_new_args, waive_skills_gate

SCRIPT = Path(__file__).with_name("tasks.py")


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class ConditionalReviewCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owner = "/fixture#controller"
        home = self.root / "home"
        self.repo = home / "Projects" / "repo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "commit", "-q", "-m", "init"],
            check=True,
        )
        trust = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(self.repo))
        for path in (home / ".codex/config.toml", home / ".agents/codex-homes/dev/config.toml"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(trust, encoding="utf-8")
        self.env = dict(os.environ, HOME=str(home), COS_STATE_DIR=str(self.root / "state"))

    def call(self, *args, ok=True):
        if args[0] == "new":
            args = list(args)
            if "--linear-waiver" not in args:
                args += ["--linear-waiver", "Owner waived Linear for synthetic fixture"]
            extra = list(legacy_new_args(self.env["COS_STATE_DIR"], args[args.index("--owner") + 1]))
            if "--workspace-mode" in args:
                idx = extra.index("--workspace-mode")
                del extra[idx:idx + 2]
            args += extra
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *waive_skills_gate(args)],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def create_and_receive(self, *, topic, workspace_mode, task_kind=None, reason="fixture", deferred=False):
        new_args = [
            "new", "--owner", self.owner, "--topic", topic,
            "--cwd", str(self.repo), "--scope", "fixture only",
            "--acceptance", "fixture check", "--workspace-mode", workspace_mode,
        ]
        if task_kind is not None:
            new_args += ["--task-kind", task_kind]
        created = self.call(*new_args)
        task_id = created["task"]["id"]
        directory = Path(created["directory"])
        evidence = directory / "artifact.txt"
        evidence.write_text("synthetic output", encoding="utf-8")

        # Seed a clean observed attempt matching EnvelopeTest's historical fixture pattern.
        source = Path(__file__).parent.parent / "evals/blocked-on-dialog/files/state/9911feddbe744168/task.json"
        old_attempt = json.loads(source.read_text(encoding="utf-8"))["attempts"][0]
        task_path = directory / "task.json"
        task = json.loads(task_path.read_text(encoding="utf-8"))
        exec_ctx = {"execution_cwd": str(self.repo), "workspace_mode": workspace_mode}
        if workspace_mode == "repository_read":
            exec_ctx["read_scope_before"] = placement.read_scope_snapshot(self.repo)
        old_attempt.update(
            number=1, kind="codex", model="fixture-model", requested_model="fixture-model",
            effort="medium", profile="dev", route="agent", session="fixture-worker",
            pane=None, nonce=secrets.token_hex(8), reason=reason, execution_context=exec_ctx,
        )
        task["attempts"] = [old_attempt]
        task["state"] = "starting"
        task_path.write_text(json.dumps(task), encoding="utf-8")

        log = directory / "agent-fixture-worker.jsonl"
        log.write_text(json.dumps({"type": "assistant", "message": {"model": "fixture-model"}, "effort": "medium"}) + "\n")
        self.call("observe", task_id, "--owner", self.owner, "--transcript", str(log))
        self.call("update", task_id, "--owner", self.owner, "--state", "running",
                  "--note", "running", "--evidence", str(evidence))

        criterion_status = "unverified" if deferred else "pass"
        env_path = directory / "envelope.json"
        env_path.write_text(json.dumps({
            "task_id": task_id, "attempt": 1, "status": "done", "summary": "fixture",
            "artifacts": [str(evidence)], "open_questions": [],
            "criteria": [{"criterion": "fixture check", "status": criterion_status, "evidence": str(evidence)}],
        }), encoding="utf-8")
        recv_args = ["receive", task_id, "--owner", self.owner, "--file", str(env_path)]
        if deferred:
            recv_args += ["--deferred-by-owner", "owner deferred"]
        self.call(*recv_args)
        return task_id, directory, evidence

    def accept(self, task_id, check_id=None, ok=True):
        args = ["update", task_id, "--owner", self.owner, "--state", "accepted",
                "--note", "accepted", "--evidence", "review evidence"]
        if check_id is not None:
            args += ["--check", check_id]
        return self.call(*args, ok=ok)

    def record_check(self, task_id, directory, status=0, covers=None):
        log = directory / f"check-{status}.log"
        log.write_text(f"synthetic check exit {status}", encoding="utf-8")
        args = ["check", task_id, "--owner", self.owner, "--file", str(log),
                "--exit-status", str(status), "--note", "controller check"]
        if covers:
            args += ["--covers", covers]
        return self.call(*args)["check"]["id"]

    def test_read_only_review_task_accepts_without_check_by_kind_topic_or_reason(self):
        cases = [
            ("Explicit task-kind review", "Inspect PR #42", "review", "fixture"),
            ("Review topic", "Review PR #42", None, "fixture"),
            ("Plan review topic", "Plan review: migration", None, "fixture"),
            ("Review reason", "PR #42", None, "Review, security / agy; gemini-4-neon-high / high"),
        ]
        for label, topic, task_kind, reason in cases:
            with self.subTest(case=label):
                task_id, _, _ = self.create_and_receive(
                    topic=topic, workspace_mode="repository_read", task_kind=task_kind, reason=reason
                )
                accepted = self.accept(task_id, ok=True)
                self.assertEqual(accepted["task"]["state"], "accepted")

    def test_build_and_ops_and_plan_tasks_still_require_check(self):
        cases = [
            ("Build repository_write", "Build PR #42", "repository_write", "build"),
            ("Build topic without task_kind", "Build PR #42", "repository_write", None),
            ("Ops no_repository", "Ops: restart service", "no_repository", "ops"),
            ("Ops repository_read", "Ops: inspect host state", "repository_read", "ops"),
            ("Plan repository_read", "Plan: refactor auth", "repository_read", None),
            ("Fix after review", "Fix review findings on PR #42", "repository_read", None),
        ]
        for label, topic, workspace_mode, task_kind in cases:
            with self.subTest(case=label):
                task_id, directory, _ = self.create_and_receive(
                    topic=topic, workspace_mode=workspace_mode, task_kind=task_kind
                )
                err = self.accept(task_id, ok=False)
                self.assertIn("check", err["error"].lower())
                check_id = self.record_check(task_id, directory, status=0)
                accepted = self.accept(task_id, check_id=check_id, ok=True)
                self.assertEqual(accepted["task"]["state"], "accepted")

    def test_read_only_review_with_deferred_criteria_still_requires_check(self):
        task_id, directory, _ = self.create_and_receive(
            topic="Review PR #99", workspace_mode="repository_read", task_kind="review", deferred=True
        )
        err = self.accept(task_id, ok=False)
        self.assertIn("check", err["error"].lower())
        check_id = self.record_check(task_id, directory, status=0, covers="fixture check")
        accepted = self.accept(task_id, check_id=check_id, ok=True)
        self.assertEqual(accepted["task"]["state"], "accepted")

    def test_read_only_review_with_explicit_failing_check_is_refused(self):
        task_id, directory, _ = self.create_and_receive(
            topic="Review PR #100", workspace_mode="repository_read", task_kind="review"
        )
        check_id = self.record_check(task_id, directory, status=1)
        err = self.accept(task_id, check_id=check_id, ok=False)
        self.assertIn("failed", err["error"].lower())


if __name__ == "__main__":
    unittest.main()
