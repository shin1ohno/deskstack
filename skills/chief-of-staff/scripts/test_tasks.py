from test_quota import fixture_caller, legacy_new_args, waive_skills_gate
import tasks as task_api
import hashlib
"""Exercise ledger guarantees through the same CLI used by both harnesses."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid


SCRIPT = Path(__file__).with_name("tasks.py")


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class TasksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name) / 'home'
        self.repo = home / 'Projects' / 'repo'
        self.repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        trust = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(self.repo))
        for path in (home / '.codex/config.toml', home / '.agents/codex-homes/dev/config.toml'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(trust)
        self.env = dict(os.environ, HOME=str(home), COS_STATE_DIR=self.tmp.name + "/state",
                        COS_CALLER_CONTEXT=fixture_caller(self.tmp.name, "/socket#w1:p1"))
        self.task = self.call("new", "--owner", "/socket#w1:p1", "--topic", "A topic",
                              "--cwd", self.tmp.name, "--scope", "Local edits only",
                              "--acceptance", "Actual test passes", "--contract", "legacy")["task"]["id"]

    def call(self, *args, ok=True):
        if args[0] == "new":
            args = list(args)
            if args[args.index('--cwd') + 1] == self.tmp.name:
                args[args.index('--cwd') + 1] = str(self.repo)
            args = tuple(args)
            args += ("--linear-waiver", "Owner waived Linear for synthetic fixture")
            args += tuple(legacy_new_args(self.env['COS_STATE_DIR'], args[args.index('--owner') + 1]))
        if args[0] == "new" and "--contract" not in args:
            args += ("--contract", "legacy")
        if args[0] == 'attempt' and '--route' not in args and args[args.index('--kind') + 1] == 'codex':
            args += ('--route', 'herdr1')
        result = subprocess.run([sys.executable, str(SCRIPT), *waive_skills_gate(args)], env=self.env,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def attempt(self, kind="codex"):
        result = self.call("attempt", self.task, "--profile", "dev", "--kind", kind,
                           "--model", "default", "--reason", "Task fit")
        self.call("bind", self.task, "--pane", "w1:p2")
        return result["attempt"]

    def update(self, state, evidence=True, ok=True):
        args = ["update", self.task, "--state", state, "--note", "Observed result"]
        if evidence:
            args += ["--evidence", "Actual test output"]
        return self.call(*args, ok=ok)

    def test_acceptance_requires_review_and_evidence(self):
        self.attempt()
        self.update("running")
        self.update("accepted", ok=False)
        self.update("reviewing")
        self.update("accepted", evidence=False, ok=False)
        result = self.update("accepted")
        self.assertEqual(result["task"]["state"], "accepted")
        self.call("attempt", self.task, "--profile", "dev", "--kind", "claude", "--model", "default",
                  "--reason", "Duplicate", ok=False)
        self.assertEqual(len(self.call("list", "--owner", "/socket#w1:p1")["tasks"]), 1)
        self.call("reported", self.task, "--note", "Verified result delivered")
        self.assertEqual(self.call("list", "--owner", "/socket#w1:p1")["tasks"], [])

    def test_no_duplicate_attempt_during_ambiguous_startup(self):
        self.attempt()
        self.call("attempt", self.task, "--profile", "dev", "--kind", "codex", "--model", "default",
                  "--reason", "Resend after timeout", ok=False)
        task = self.call("show", self.task)["task"]
        self.assertEqual(len(task["attempts"]), 1)
        self.assertEqual(task["attempts"][0]["pane"], "w1:p2")

    def test_explicit_fresh_worker_rejects_controller_old_pane_and_reuse(self):
        self.attempt()
        fresh = self.call("new", "--owner", "/socket#w1:p1", "--topic", "New agent",
                          "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass",
                          "--fresh-worker")["task"]["id"]
        self.task = fresh
        reserve = ("attempt", fresh, "--profile", "dev", "--kind", "codex", "--model", "default", "--reason", "Fresh")
        self.call(*reserve)
        self.call("bind", fresh, "--pane", "w1:p1", ok=False)
        self.call("bind", fresh, "--pane", "w1:p2", ok=False)
        self.call("bind", fresh, "--pane", "w1:p3")
        self.update("reviewing")
        self.update("retry")
        self.call(*reserve, "--reuse-agent", ok=False)
        self.call(*reserve)
        self.call("bind", fresh, "--pane", "w1:p3", ok=False)
        self.call("bind", fresh, "--pane", "w1:p4")

    def test_budget_and_explicit_extension_preserve_original_criteria(self):
        names = []
        for kind in ("codex", "codex", "codex"):
            names.append(self.attempt(kind)["agent"])
            self.update("reviewing")
            result = self.update("retry")
        self.assertEqual(len(set(names)), 3)
        self.assertEqual(result["task"]["state"], "needs-user")
        self.call("attempt", self.task, "--profile", "dev", "--kind", "claude", "--model", "default",
                  "--reason", "Fourth attempt", ok=False)
        root = Path(self.env['COS_STATE_DIR'])
        current = task_api.read_task(root, self.task)
        lineage_digest = task_api.lineage_snapshot(root, current)['digest']
        request = {'kind': 'attempt extension', 'task': self.task, 'current_max_attempts': 3,
                   'requested_max_attempts': 4, 'lineage_digest': lineage_digest,
                   'question': 'Allow one extra attempt?', 'approved_answer': 'Yes'}
        request_path = root / self.task / 'extension-request.json'
        request_path.write_text(json.dumps(request))
        decision = {'kind': 'owner decision via question tool', 'task': self.task,
                    'request': str(request_path), 'request_sha256': hashlib.sha256(request_path.read_bytes()).hexdigest(),
                    'question': request['question'], 'answer': 'Yes', 'asked_by': 'fixture-controller',
                    'granted': {'max_attempts': 4, 'lineage_digest': lineage_digest}}
        decision_path = root / self.task / 'extension-decision.json'
        decision_path.write_text(json.dumps(decision))
        self.call("extend", self.task, "--max-attempts", "4", "--note", "User: try once more",
                  "--decision-file", str(decision_path), "--decision-sha256", hashlib.sha256(decision_path.read_bytes()).hexdigest(),
                  "--decision-key", "/answer")
        self.attempt("codex")
        self.assertEqual(self.call("show", self.task)["task"]["acceptance"],
                         ["Actual test passes"])

    def test_contexts_are_separate_and_reports_survive_resumption(self):
        self.assertEqual(self.call("list", "--owner", "/other-socket#w1:p1")["tasks"], [])
        self.call("reported", self.task, "--note", "Already told user")
        task = self.call("show", self.task)["task"]
        self.assertEqual(task["last_report"]["note"], "Already told user")
        path = Path(self.env["COS_STATE_DIR"]) / self.task / "task.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_parallel_reservation_has_one_winner(self):
        argv = [sys.executable, str(SCRIPT), "attempt", self.task, "--profile", "dev", "--kind", "codex",
                "--model", "default", "--reason", "Concurrent reservation", "--route", "herdr1"]
        processes = [subprocess.Popen(argv, env=self.env, text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for _ in range(2)]
        for process in processes:
            process.communicate(timeout=10)
        self.assertEqual(sorted(process.returncode for process in processes), [0, 1])
        self.assertEqual(len(self.call("show", self.task)["task"]["attempts"]), 1)

    def test_pane_identity_and_execution_cannot_be_guessed(self):
        self.call("attempt", self.task, "--profile", "dev", "--kind", "codex", "--model", "default",
                  "--reason", "Initial choice")
        self.update("running", ok=False)
        self.call("bind", self.task, "--pane", "w1:p2")
        self.call("bind", self.task, "--pane", "w2:p9", ok=False)
        self.call("show", "../../outside", ok=False)
        self.update("needs-user", evidence=False)
        self.update("reviewing")
        self.update("cancelled", evidence=False)
        self.update("reviewing", ok=False)

    def test_interrupted_supervision_resumes_without_new_attempt(self):
        original = self.attempt()
        self.update("running")
        self.update("needs-user", evidence=False)
        self.update("running", evidence=False, ok=False)
        result = self.update("running")
        self.assertEqual(result["task"]["attempts"][0]["agent"], original["agent"])
        self.assertEqual(len(result["task"]["attempts"]), 1)

    def test_correction_keeps_live_agent_name_but_consumes_budget(self):
        original = self.attempt()
        self.update("reviewing")
        self.update("retry")
        result = self.call("attempt", self.task, "--profile", "dev", "--kind", "codex", "--model", "default",
                           "--reason", "Correct the failing criterion", "--reuse-agent")
        self.assertEqual(result["attempt"]["agent"], original["agent"])
        self.assertEqual(result["attempt"]["number"], 2)
        self.call("bind", self.task, "--pane", "w1:p2")
        self.update("reviewing")
        self.update("retry")
        self.call("attempt", self.task, "--profile", "dev", "--kind", "claude", "--model", "default",
                  "--reason", "Mismatched reuse", "--reuse-agent", ok=False)

    def reserve_route(self, route="herdr1", *extra, ok=True):
        return self.call("attempt", self.task, "--profile", "dev", "--kind", "codex",
                         "--model", "default", "--reason", "Route test", "--route", route,
                         *extra, ok=ok)

    def retry_route(self):
        self.call("bind", self.task, "--pane", "w1:p2")
        self.update("reviewing")
        self.update("retry")

    def plan_file(self, name="plan.json", route="herdr1"):
        path = Path(self.tmp.name) / name
        path.write_text(json.dumps({"route": route, "harness": "codex", "launch_ready": True}))
        return str(path)

    def test_omitted_route_is_derived_and_explicit_legacy_route_is_kept(self):
        attempt = self.attempt('claude')
        self.assertEqual(attempt["route"], "herdr1")
        self.assertIsNone(attempt["plan"])
        self.update("reviewing")
        self.update("retry")
        legacy = self.call("attempt", self.task, "--profile", "dev", "--kind", "claude", "--model", "default",
                           "--reason", "Old caller", "--route", "herdr")["attempt"]
        self.assertEqual((legacy["route"], legacy["route_decision"]["route"]), ("herdr", "herdr1"))

    def test_reuse_inherits_plan_when_omitted_or_identical(self):
        plan = self.plan_file()
        first = self.reserve_route("herdr1", "--plan", plan)["attempt"]
        self.retry_route()
        second = self.reserve_route("herdr1", "--reuse-agent")["attempt"]
        self.assertEqual(second["plan"], plan)  # Review S1.
        self.assertEqual(second["agent"], first["agent"])
        self.retry_route()
        third = self.reserve_route("herdr1", "--reuse-agent", "--plan", plan)["attempt"]
        self.assertEqual(third["plan"], plan)
        self.assertEqual(self.call("show", self.task)["task"]["attempts"][-1]["plan"], plan)

    def test_reuse_cannot_attach_a_plan_to_default_launch(self):
        self.reserve_route()
        self.retry_route()
        error = self.reserve_route("herdr1", "--reuse-agent", "--plan", self.plan_file(), ok=False)
        self.assertIn("launch plan", error["error"])  # Review S2.
        self.assertEqual(len(self.call("show", self.task)["task"]["attempts"]), 1)
        self.assertIsNone(self.reserve_route("herdr1", "--reuse-agent")["attempt"]["plan"])

    def test_reuse_cannot_replace_plan_or_route(self):
        fixture_caller(self.tmp.name, "/socket#w1:p1", "hc")
        self.reserve_route("hc", "--plan", self.plan_file(route="hc"))
        self.retry_route()
        error = self.reserve_route("hc", "--reuse-agent", "--plan",
                                   self.plan_file("other.json", "hc"), ok=False)
        self.assertIn("launch plan", error["error"])
        error = self.reserve_route("herdr1", "--reuse-agent", ok=False)
        self.assertIn("route", error["error"])
        self.assertIn("hc", error["error"])
        self.assertIn("herdr1", error["error"])
        self.assertEqual(len(self.call("show", self.task)["task"]["attempts"]), 1)

    def test_plan_requires_existing_absolute_file_and_matching_route(self):
        invalid = ["relative.json", str(Path(self.tmp.name) / "missing.json"), self.tmp.name,
                   self.plan_file("wrong-route.json", "hc")]
        malformed = Path(self.tmp.name) / "malformed.json"
        malformed.write_text("not json")
        invalid.append(str(malformed))
        for path in invalid:
            with self.subTest(path=path):
                self.reserve_route("herdr1", "--plan", path, ok=False)
                self.assertEqual(self.call("show", self.task)["task"]["attempts"], [])

    def test_context_block_before_dispatch_cannot_invent_an_attempt(self):
        self.update("needs-user", evidence=False)
        self.update("starting", ok=False)
        self.assertEqual(self.call("show", self.task)["task"]["attempts"], [])
        self.call("attempt", self.task, "--profile", "dev", "--kind", "codex", "--model", "default",
                  "--reason", "Live controller context restored")
        self.update("needs-user", evidence=False)
        self.update("starting")
        self.call("bind", self.task, "--pane", "w1:p2")

    def test_attempt_requires_an_explicit_profile(self):
        strict = self.call("new", "--owner", "/socket#w1:p1", "--topic", "Profiled",
                           "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass",
                           "--contract", "envelope-v1")["task"]["id"]
        for task, owner in ((self.task, ()), (strict, ("--owner", "/socket#w1:p1"))):
            argv = [sys.executable, str(SCRIPT), "attempt", task, *owner, "--kind", "claude",
                    "--model", "opus", "--effort", "high", "--reason", "No profile chosen"]
            refused = subprocess.run(argv, env=self.env, text=True, capture_output=True, timeout=10)
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn("--profile", refused.stderr)
            self.assertEqual(self.call("show", task)["task"]["attempts"], [])
            self.assertEqual(self.call("show", task)["task"]["state"], "queued")
        result = self.call("attempt", strict, "--owner", "/socket#w1:p1", "--profile", "writing",
                           "--kind", "claude", "--model", "opus", "--effort", "high",
                           "--reason", "Documents row")
        self.assertEqual(result["attempt"]["profile"], "writing")
        self.assertEqual(self.call("show", strict)["task"]["attempts"][-1]["profile"], "writing")

    def test_each_attempt_gets_its_own_nonce(self):
        first = self.attempt()
        self.assertRegex(first["nonce"], r"^[0-9a-f]{16}$")
        shown = self.call("show", self.task)["task"]["attempts"][-1]
        self.assertEqual(shown["nonce"], first["nonce"])
        self.update("needs-user", evidence=False)
        second = self.call("attempt", self.task, "--profile", "dev", "--kind", "codex",
                           "--model", "default", "--reason", "Retry", "--reuse-agent")["attempt"]
        self.assertRegex(second["nonce"], r"^[0-9a-f]{16}$")
        self.assertNotEqual(second["nonce"], first["nonce"])
        attempts = self.call("show", self.task)["task"]["attempts"]
        self.assertEqual([a["nonce"] for a in attempts], [first["nonce"], second["nonce"]])

    def test_pr_records_valid_github_pull_request_urls(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/sample-co/setup/pull/1234"
        result = self.call("pr", self.task, "--owner", owner, "--url", url)
        self.assertTrue(result["added"])
        self.assertEqual(result["task"]["pr"], [{"url": url, "repo": "sample-co/setup", "number": 1234,
                                                 "added_at": result["task"]["pr"][0]["added_at"]}])
        self.assertEqual(result["task"]["history"][-1]["note"], "Pull request recorded: " + url)
        again = self.call("pr", self.task, "--owner", owner, "--url", url)
        self.assertFalse(again["added"])
        self.assertEqual(len(again["task"]["pr"]), 1)
        for bad in ("http://github.com/o/r/pull/1", "https://github.example.com/o/r/pull/1",
                    "https://github.com/o/r/issues/1", "https://github.com/o/r/pull/0",
                    "https://github.com/o/r/pull/1?x=1", "https://github.com/o/r/pull/1#c",
                    "https://github.com/o/r/pull/1/files", "https://github.com/o/../pull/1",
                    "https://github.com/-o/r/pull/1", "https:" "//user" "@github.com/o/r/pull/1",
                    "https://github.com/o/r/pull/1\n", "github.com/o/r/pull/1"):
            self.call("pr", self.task, "--owner", owner, "--url", bad, ok=False)
        self.call("pr", self.task, "--owner", "/socket#w9:p9", "--url",
                  "https://github.com/o/r/pull/2", ok=False)
        self.assertEqual([p["url"] for p in self.call("show", self.task)["task"]["pr"]], [url])

    def test_merged_refuses_unrecorded_pull_request(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/example/repo/pull/7"
        error = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40, ok=False)
        self.assertIn("record the pull request with `pr` before `merged`", error["error"])
        self.assertNotIn("pr", self.call("show", self.task)["task"])

    def test_merged_refuses_malformed_sha(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/example/repo/pull/7"
        self.call("pr", self.task, "--owner", owner, "--url", url)
        for bad in ("a" * 39, "A" * 40, "g" * 40, "a" * 40 + "\n"):
            error = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", bad, ok=False)
            self.assertIn("--sha must be the 40-hex merge commit", error["error"])
        self.assertNotIn("merge", self.call("show", self.task)["task"]["pr"][0])

    def test_merged_refuses_a_different_second_merge(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/example/repo/pull/7"
        self.call("pr", self.task, "--owner", owner, "--url", url)
        self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40)
        error = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "b" * 40, ok=False)
        self.assertIn("a different merge is already recorded for " + url, error["error"])
        self.assertEqual(self.call("show", self.task)["task"]["pr"][0]["merge"]["sha"], "a" * 40)

    def test_merged_amends_a_later_branch_deletion_only(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/example/repo/pull/7"
        self.call("pr", self.task, "--owner", owner, "--url", url)
        self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40)
        amended = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40,
                            "--deleted-branch")
        self.assertTrue(amended["added"])
        merge = amended["task"]["pr"][0]["merge"]
        self.assertEqual((merge["sha"], merge["by"], merge["deleted_branch"]), ("a" * 40, "controller", True))
        self.assertIn("amended_at", merge)
        self.assertEqual(amended["task"]["history"][-1]["note"], "Controller merge amended: " + url)
        events = len(amended["task"]["history"])
        for extra in (("--by", "owner", "--deleted-branch"), ()):
            error = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40, *extra,
                              ok=False)
            self.assertIn("a different merge is already recorded", error["error"])
        task = self.call("show", self.task)["task"]
        self.assertEqual(len(task["history"]), events)
        self.assertEqual(task["pr"][0]["merge"]["deleted_branch"], True)

    def test_merged_by_owner_and_foreign_owner(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/example/repo/pull/7"
        self.call("pr", self.task, "--owner", owner, "--url", url)
        self.call("merged", self.task, "--owner", "/socket#w9:p9", "--url", url, "--sha", "a" * 40, ok=False)
        self.assertNotIn("merge", self.call("show", self.task)["task"]["pr"][0])
        recorded = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40, "--by", "owner")
        self.assertEqual(recorded["task"]["pr"][0]["merge"]["by"], "owner")
        self.assertEqual(recorded["task"]["history"][-1]["note"], "Owner merge recorded: " + url)
        self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "a" * 40, ok=False)

    def test_merged_is_idempotent(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/example/repo/pull/7"
        self.call("pr", self.task, "--owner", owner, "--url", url)
        first = self.call("merged", self.task, "--owner", owner, "--url", url,
                          "--sha", "a" * 40, "--deleted-branch")
        self.assertTrue(first["added"])
        self.assertEqual(first["task"]["history"][-1]["note"], "Controller merge recorded: " + url)
        self.assertEqual(first["task"]["pr"][0]["merge"]["deleted_branch"], True)
        again = self.call("merged", self.task, "--owner", owner, "--url", url,
                          "--sha", "a" * 40, "--deleted-branch")
        self.assertFalse(again["added"])
        self.assertEqual(len(again["task"]["history"]), len(first["task"]["history"]))

    def test_pr_records_the_pr_window_fields_together(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/o/r/pull/11"
        auth = self.tmp.name + "/authorization.md"
        gate = ("--head", "a" * 40, "--branch", "fix/x", "--deadline-at", "2026-12-08T05:30:26Z",
                "--merge-mode", "controller", "--authorization", auth, "--also-require", "role-equivalence")
        for partial in (gate[:2], gate[:6], ("--merge-mode", "owner"), ("--also-require", "x"),
                        ("--head", "a" * 39) + gate[2:], gate[:8]):
            self.call("pr", self.task, "--owner", owner, "--url", url, *partial, ok=False)
        bad_time = list(gate)
        bad_time[5] = "2026-12-08T05:30:26"
        self.call("pr", self.task, "--owner", owner, "--url", url, *bad_time, ok=False)
        relative = list(gate)
        relative[9] = "authorization.md"
        self.call("pr", self.task, "--owner", owner, "--url", url, *relative, ok=False)
        self.assertNotIn("pr", self.call("show", self.task)["task"])
        result = self.call("pr", self.task, "--owner", owner, "--url", url, *gate)
        self.assertTrue(result["added"])
        entry = result["task"]["pr"][0]
        self.assertEqual({k: entry[k] for k in ("head", "branch", "deadline_at", "merge_mode", "authorization",
                                                "also_require")},
                         {"head": "a" * 40, "branch": "fix/x", "deadline_at": "2026-12-08T05:30:26+00:00",
                          "merge_mode": "controller", "authorization": auth, "also_require": ["role-equivalence"]})
        self.assertEqual(result["task"]["history"][-1]["note"],
                         "Pull request opened through the PR window gate: " + url)
        self.assertFalse(self.call("pr", self.task, "--owner", owner, "--url", url, *gate)["added"])
        self.assertFalse(self.call("pr", self.task, "--owner", owner, "--url", url)["added"])
        other = list(gate)
        other[1] = "b" * 40
        error = self.call("pr", self.task, "--owner", owner, "--url", url, *other, ok=False)
        self.assertIn("a different PR window record already exists", error["error"])
        owner_mode = self.call("pr", self.task, "--owner", owner, "--url", "https://github.com/o/r/pull/12",
                               "--head", "c" * 40, "--branch", "fix/y", "--deadline-at",
                               "2026-12-08T14:30:26+09:00", "--merge-mode", "owner")
        second = owner_mode["task"]["pr"][1]
        self.assertEqual((second["deadline_at"], second["authorization"], second["also_require"]),
                         ("2026-12-08T05:30:26+00:00", None, []))
        listed = self.call("prs", "--owner", owner)["prs"]
        self.assertEqual([p["deadline_at"] for p in listed], [entry["deadline_at"], second["deadline_at"]])

    def test_pr_closed_is_recorded_once_and_blocks_a_merge_record(self):
        owner = "/socket#w1:p1"
        url = "https://github.com/o/r/pull/13"
        self.call("pr-closed", self.task, "--owner", owner, "--url", url, "--reason", "deadline",
                  "--head", "a" * 40, ok=False)
        self.call("pr", self.task, "--owner", owner, "--url", url)
        for bad in (("--reason", "red", "--head", "a" * 39),
                    ("--reason", "red", "--head", "a" * 40, "--at", "yesterday")):
            self.call("pr-closed", self.task, "--owner", owner, "--url", url, *bad, ok=False)
        unknown = subprocess.run([sys.executable, str(SCRIPT), "pr-closed", self.task, "--owner", owner, "--url",
                                  url, "--reason", "stale", "--head", "a" * 40], env=self.env, text=True,
                                 capture_output=True, timeout=10)
        self.assertEqual(unknown.returncode, 2, unknown.stderr)
        self.call("pr-closed", self.task, "--owner", "/socket#w9:p9", "--url", url, "--reason", "red",
                  "--head", "a" * 40, ok=False)
        first = self.call("pr-closed", self.task, "--owner", owner, "--url", url, "--reason", "deadline",
                          "--head", "a" * 40, "--at", "2026-12-08T05:29:56Z")
        self.assertTrue(first["added"])
        closed = first["task"]["pr"][0]["closed"]
        self.assertEqual((closed["reason"], closed["head"], closed["at"]),
                         ("deadline", "a" * 40, "2026-12-08T05:29:56+00:00"))
        self.assertEqual(first["task"]["history"][-1]["note"],
                         "Pull request closed by the PR window gate (deadline), branch kept: " + url)
        self.assertEqual(first["task"]["history"][-1]["pr_closed"]["url"], url)
        again = self.call("pr-closed", self.task, "--owner", owner, "--url", url, "--reason", "deadline",
                          "--head", "a" * 40)
        self.assertFalse(again["added"])
        self.assertEqual(len(again["task"]["history"]), len(first["task"]["history"]))
        error = self.call("pr-closed", self.task, "--owner", owner, "--url", url, "--reason", "red",
                          "--head", "a" * 40, ok=False)
        self.assertIn("a different close is already recorded", error["error"])
        error = self.call("merged", self.task, "--owner", owner, "--url", url, "--sha", "b" * 40, ok=False)
        self.assertIn("recorded closed by the PR window gate", error["error"])
        merged_url = "https://github.com/o/r/pull/14"
        self.call("pr", self.task, "--owner", owner, "--url", merged_url)
        self.call("merged", self.task, "--owner", owner, "--url", merged_url, "--sha", "b" * 40)
        error = self.call("pr-closed", self.task, "--owner", owner, "--url", merged_url, "--reason", "deadline",
                          "--head", "a" * 40, ok=False)
        self.assertIn("a merge is already recorded", error["error"])
        self.assertEqual(self.call("prs", "--owner", owner)["prs"][0]["closed"]["reason"], "deadline")

    def test_pr_keeps_the_envelope_schema(self):
        self.call("pr", self.task, "--owner", "/socket#w1:p1", "--url",
                  "https://github.com/o/r/pull/9")
        task = self.call("show", self.task)["task"]
        self.assertNotIn("envelope", task)
        self.assertEqual(task["pr"][0]["number"], 9)

    def test_prs_lists_unfinished_tasks_of_this_owner(self):
        owner = "/socket#w1:p1"
        other = self.call("new", "--owner", "/socket#w9:p9", "--topic", "Other", "--cwd", self.tmp.name,
                          "--scope", "Local", "--acceptance", "Pass")["task"]["id"]
        done = self.call("new", "--owner", owner, "--topic", "Done", "--cwd", self.tmp.name,
                         "--scope", "Local", "--acceptance", "Pass")["task"]["id"]
        self.call("pr", self.task, "--owner", owner, "--url", "https://github.com/o/r/pull/1")
        self.call("pr", self.task, "--owner", owner, "--url", "https://github.com/o/s/pull/2")
        self.call("pr", other, "--owner", "/socket#w9:p9", "--url", "https://github.com/o/r/pull/3")
        self.call("pr", done, "--owner", owner, "--url", "https://github.com/o/r/pull/4")
        self.call("update", done, "--owner", owner, "--state", "cancelled", "--note", "Withdrawn")
        listed = self.call("prs", "--owner", owner)["prs"]
        self.assertEqual([(p["task_id"], p["repo"], p["number"]) for p in listed],
                         [(self.task, "o/r", 1), (self.task, "o/s", 2)])
        self.assertEqual({p["state"] for p in listed}, {"queued"})
        self.assertEqual(self.call("prs", "--owner", "/socket#w5:p5")["prs"], [])
        before = (Path(self.tmp.name) / "state" / self.task / "task.json").stat().st_mtime_ns
        self.call("prs", "--owner", owner)
        self.assertEqual((Path(self.tmp.name) / "state" / self.task / "task.json").stat().st_mtime_ns,
                         before)

    def test_journal_appends_one_cleaned_line_per_call(self):
        owner = "/socket#w1:p1"
        first = self.call("journal", "--owner", owner, "--text", "Reported task a1b2 to the owner")
        path = Path(first["journal"])
        self.assertEqual(path.parent, Path(self.tmp.name).resolve() / "state" / "journal")
        self.assertRegex(path.name, r"^\d{4}-\d{2}-\d{2}\.md$")
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.call("journal", "--owner", owner, "--text", "Owner chose\noption 2 \x1b[1m`now`‮")
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^- \d{2}:\d{2} Reported task a1b2 to the owner$")
        self.assertRegex(lines[1], r"^- \d{2}:\d{2} Owner chose option 2 'now'$")
        self.assertEqual(first["line"], lines[0])
        self.call("journal", "--owner", owner, "--text", "x" * 301, ok=False)
        self.call("journal", "--owner", owner, "--text", "​\x07", ok=False)
        self.call("journal", "--owner", owner, "--text", "y" * 300)
        self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 3)

    def test_journal_refuses_a_symlinked_directory(self):
        state = Path(self.tmp.name) / "state"
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        (state / "journal").symlink_to(elsewhere)
        self.call("journal", "--owner", "/socket#w1:p1", "--text", "Should not land", ok=False)
        self.assertEqual(list(elsewhere.iterdir()), [])


    def other_task(self, topic):
        return self.call("new", "--owner", "/socket#w1:p1", "--topic", topic,
                         "--cwd", self.tmp.name, "--scope", "Local edits only",
                         "--acceptance", "Actual test passes")["task"]["id"]

    def wait_on(self, task, on, ok=True, owner="/socket#w1:p1"):
        args = ["wait-on", task, "--on", on, "--note", "Owner decided; resume after the fix merges",
                "--evidence", "decision.json"]
        if owner:
            args += ["--owner", owner]
        return self.call(*args, ok=ok)

    def needs_user(self, task):
        self.call("update", task, "--state", "needs-user", "--note", "Owner decision pending")

    def test_wait_on_records_a_dependency_of_a_needs_user_task(self):
        other = self.other_task("Dependency")
        self.assertIn("needs-user", self.wait_on(self.task, other, ok=False)["error"])
        self.needs_user(self.task)
        self.assertIn("itself", self.wait_on(self.task, self.task, ok=False)["error"])
        self.assertIn("does not exist", self.wait_on(self.task, "0123456789abcdef", ok=False)["error"])
        self.wait_on(self.task, "not-a-task", ok=False)
        self.wait_on(self.task, other, ok=False, owner=None)
        self.wait_on(self.task, other, ok=False, owner="/socket#w9:p9")
        done = self.other_task("Finished elsewhere")
        self.call("update", done, "--state", "cancelled", "--note", "Dropped")
        self.assertIn("already cancelled", self.wait_on(self.task, done, ok=False)["error"])
        task = self.wait_on(self.task, other)["task"]
        self.assertEqual(task["state"], "needs-user")
        self.assertEqual(task["waiting_on"]["task"], other)
        self.assertEqual(task["waiting_on"]["evidence"], ["decision.json"])
        self.assertEqual(task["history"][-1]["waiting_on"], task["waiting_on"])
        self.needs_user(other)
        self.assertIn("cycle", self.wait_on(other, self.task, ok=False)["error"])
        third = self.other_task("Chain")
        self.needs_user(third)
        self.wait_on(other, third)
        self.assertIn("cycle", self.wait_on(third, self.task, ok=False)["error"])

    def test_wait_on_ends_at_the_next_transition(self):
        other = self.other_task("Dependency")
        self.needs_user(self.task)
        self.wait_on(self.task, other)
        task = self.call("attempt", self.task, "--profile", "dev", "--kind", "codex",
                         "--model", "default", "--reason", "Dependency merged")["task"]
        self.assertNotIn("waiting_on", task)
        self.assertEqual(task["history"][-1]["cleared_wait"]["task"], other)
        third = self.other_task("Cancelled while waiting")
        self.needs_user(third)
        self.wait_on(third, other)
        task = self.call("update", third, "--state", "cancelled", "--note", "Dropped")["task"]
        self.assertNotIn("waiting_on", task)
        self.assertEqual(task["history"][-1]["cleared_wait"]["task"], other)

    OWNER = "/socket#w1:p1"
    FIRST = "11111111-1111-1111-1111-111111111111"
    SECOND = "22222222-2222-2222-2222-222222222222"

    def ledger(self, change=None):
        path = Path(self.env["COS_STATE_DIR"]) / self.task / "task.json"
        task = json.loads(path.read_text())
        if change:
            change(task)
            path.write_text(json.dumps(task))
        return task

    def criteria(self, *extra, ok=True):
        return self.call("criteria", self.task, "--owner", self.OWNER, "--acceptance", "Changed check",
                         "--note", "Owner changed the goal", *extra, ok=ok)

    def three_attempts(self):
        """Attempts 1 and 2 end by criteria; attempt 3 is live, as after a re-filed run."""
        self.attempt()
        self.update("running")
        self.criteria("--end-attempt")
        self.attempt()
        self.criteria("--end-attempt")
        self.attempt()
        self.update("running")

        def sessions(task):
            task["attempts"][0]["native_session"] = self.FIRST
            task["attempts"][1]["observed_session"] = self.SECOND
        self.ledger(sessions)
        evidence = Path(self.tmp.name) / "no-background-work.txt"
        evidence.write_text("worker transcript shows no background waits")
        return str(evidence)

    def settle(self, number, session, evidence, *extra, ok=True):
        return self.call("settle", self.task, "--owner", self.OWNER, "--attempt", str(number),
                         "--session-id", session, "--evidence", evidence,
                         "--note", "Transcript shows the run finished", *extra, ok=ok)

    def test_criteria_refuses_a_live_attempt_without_end_attempt(self):
        self.attempt()
        for state in ("starting", "running"):
            if state == "running":
                self.update("running")
            before = self.ledger()
            error = self.criteria(ok=False)["error"]
            self.assertIn("attempt 1", error)
            self.assertIn(state, error)
            self.assertIn("--end-attempt", error)
            self.assertEqual(self.ledger(), before)
        result = self.criteria("--end-attempt")
        self.assertEqual(result["ended_attempt"], 1)
        task = result["task"]
        self.assertEqual(task["state"], "retry")
        self.assertIn("ended_at", task["attempts"][0])
        self.assertEqual(task["acceptance"], ["Changed check"])
        self.assertEqual(task["history"][-1]["criteria_change"]["attempt"], 1)
        self.attempt()
        result = self.criteria("--end-attempt")
        self.assertEqual(result["ended_attempt"], 2)
        self.assertEqual(result["task"]["state"], "retry")

    def test_criteria_outside_a_live_attempt_is_unchanged(self):
        result = self.criteria()
        self.assertNotIn("ended_attempt", result)
        self.assertEqual(result["task"]["state"], "queued")
        self.attempt()
        self.update("running")
        self.update("reviewing")
        result = self.criteria()
        self.assertNotIn("ended_attempt", result)
        self.assertEqual(result["task"]["state"], "retry")
        self.assertIn("ended_at", result["task"]["attempts"][0])
        self.attempt()
        self.needs_user(self.task)
        result = self.criteria("--end-attempt")
        self.assertNotIn("ended_attempt", result)
        self.assertEqual(result["task"]["state"], "retry")
        result = self.criteria()
        self.assertNotIn("ended_attempt", result)
        self.call("update", self.task, "--state", "cancelled", "--note", "Dropped")
        self.assertIn("completed task", self.criteria(ok=False)["error"])
        self.assertIn("completed task", self.criteria("--end-attempt", ok=False)["error"])

    def test_settle_records_an_ended_earlier_attempt_only(self):
        evidence = self.three_attempts()
        before = self.ledger()
        refusals = [
            ((3, self.FIRST, evidence), "latest attempt"),
            ((4, self.FIRST, evidence), "no such attempt"),
            ((1, self.SECOND, evidence), "matches neither"),
            ((2, self.FIRST, evidence), "matches neither"),
            ((1, "not-a-uuid", evidence), "session UUID"),
            ((1, self.FIRST, "no-background-work.txt"), "absolute regular file"),
            ((1, self.FIRST, evidence + ".missing"), "absolute regular file"),
            ((1, self.FIRST, self.tmp.name), "absolute regular file"),
        ]
        for argv, message in refusals:
            with self.subTest(argv=argv):
                self.assertIn(message, self.settle(*argv, ok=False)["error"])
                self.assertEqual(self.ledger(), before)
        link = Path(self.tmp.name) / "evidence-link.txt"
        link.symlink_to(evidence)
        self.assertIn("regular file", self.settle(1, self.FIRST, str(link), ok=False)["error"])
        self.assertIn("--session-id", self.call(
            "settle", self.task, "--owner", self.OWNER, "--attempt", "1", "--evidence", evidence,
            "--note", "No session", ok=False)["error"])
        self.assertIn("owner", self.call(
            "settle", self.task, "--attempt", "1", "--session-id", self.FIRST,
            "--evidence", evidence, "--note", "No owner", ok=False)["error"])
        self.assertEqual(self.ledger(), before)

        result = self.settle(1, self.FIRST, evidence)
        self.assertEqual(result["settled_attempt"], 1)
        task = result["task"]
        self.assertEqual(task["state"], "running")
        self.assertNotIn("worker_settled", task)
        self.assertEqual(task["attempts"], before["attempts"])
        self.assertEqual(task["history"][:-1], before["history"])
        self.assertEqual(task["history"][-1]["settlement"],
                         # answer-2-legacy-settlement.md: #1340's record plus the legacy evidence class.
                         {"attempt": 1, "native_session": self.FIRST, "no_background_work": True,
                          "evidence_class": "legacy controller attestation; no native process proof"})
        self.assertEqual(task["history"][-1]["evidence"], [evidence])
        self.assertIn("already settled", self.settle(1, self.FIRST, evidence, ok=False)["error"])
        # The observed session also identifies an attempt, in any task state.
        self.call("update", self.task, "--state", "cancelled", "--note", "Dropped")
        task = self.settle(2, self.SECOND, evidence)["task"]
        self.assertEqual(task["state"], "cancelled")
        self.assertNotIn("worker_settled", task)
        self.assertEqual(task["history"][-1]["settlement"]["attempt"], 2)
        self.assertEqual(len([e for e in task["history"] if e.get("settlement")]), 2)

    def test_settle_without_attempt_keeps_the_latest_attempt_path(self):
        self.three_attempts()
        self.assertIn("needs-user/cancelled", self.call(
            "settle", self.task, "--owner", self.OWNER, "--session-id", self.FIRST,
            "--evidence", "relative evidence", "--note", "Running", ok=False)["error"])
        self.needs_user(self.task)
        task = self.call("settle", self.task, "--owner", self.OWNER, "--session-id", self.SECOND,
                         "--evidence", "relative evidence", "--note", "Settled")["task"]
        self.assertTrue(task["worker_settled"])
        self.assertEqual(task["attempts"][-1]["native_session"], self.SECOND)
        self.assertEqual(task["history"][-1]["settlement"]["attempt"], 3)
        # An earlier attempt settles separately even after the latest one did.
        self.assertIn("latest attempt", self.call(
            "settle", self.task, "--owner", self.OWNER, "--attempt", "3", "--session-id", self.SECOND,
            "--evidence", str(Path(self.tmp.name) / "no-background-work.txt"), "--note", "x",
            ok=False)["error"])

    def test_derive_slug_vectors(self):
        vectors = [
            ("Plan: Chief of Staff skill improvements", "plan-chief-of"),
            ("設定ファイルの確認", "task"),
            ("2026 audit", "audit"),
            ("2026 123", "task"),
            ("internationalization", "internationaliza"),
            ("", "task"),
            ("   ---   ", "task"),
            ("v2 2026 audit", "v2-2026-audit"),
        ]
        for topic, expected in vectors:
            with self.subTest(topic=topic):
                slug = task_api.derive_slug(topic)
                self.assertEqual(slug, expected)
                self.assertLessEqual(len(slug), 16)
                self.assertRegex(slug, task_api.SLUG_RE)

    def test_new_slug_validation_and_worker_name_grammar(self):
        state = Path(self.env["COS_STATE_DIR"])
        before_dirs = sorted(p.name for p in state.iterdir() if p.is_dir())
        for bad in ("Plan", "PLAN", "a" * 17, "a" * 19, "1abc", "2026-audit", "a--b", "abc-", "-abc", "a_b", "a b", ""):
            with self.subTest(bad=bad):
                self.call("new", "--owner", self.OWNER, "--topic", "Slug check", f"--slug={bad}",
                          "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass", ok=False)
        self.assertEqual(sorted(p.name for p in state.iterdir() if p.is_dir()), before_dirs)

        explicit_slug = "a" * 16
        created = self.call("new", "--owner", self.OWNER, "--topic", "Long explicit slug",
                            "--slug", explicit_slug, "--cwd", self.tmp.name,
                            "--scope", "Local", "--acceptance", "Pass")["task"]
        self.assertEqual(created["slug"], explicit_slug)
        first = self.call("attempt", created["id"], "--profile", "dev", "--kind", "codex",
                          "--model", "default", "--reason", "First")["attempt"]
        self.assertEqual(first["agent"], f"cos-{explicit_slug}-{created['id'][:8]}-1")
        self.assertLessEqual(len(first["agent"]), 32)

        name_99 = task_api.worker_name(created, 99)
        self.assertEqual(name_99, f"cos-{explicit_slug}-{created['id'][:8]}-99")
        self.assertLessEqual(len(name_99), 32)
        with self.assertRaises(ValueError):
            task_api.worker_name(created, 100)
        with self.assertRaises(ValueError):
            task_api.worker_name({"id": created["id"], "slug": "a" * 15}, 100)

        derived = self.call("new", "--owner", self.OWNER,
                            "--topic", "Plan: Chief of Staff skill improvements",
                            "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass")["task"]
        self.assertEqual(derived["slug"], "plan-chief-of")
        derived_attempt = self.call("attempt", derived["id"], "--profile", "dev", "--kind", "codex",
                                    "--model", "default", "--reason", "Derived")["attempt"]
        self.assertEqual(derived_attempt["agent"], f"cos-plan-chief-of-{derived['id'][:8]}-1")

        # Invalid or over-32 slugs in task.json must be refused before any reservation side effect.
        for bad_slug in ("a" * 17, "a" * 18, "Bad", "1bad"):
            with self.subTest(bad_slug=bad_slug):
                bad_task = self.call("new", "--owner", self.OWNER, "--topic", "Tampered",
                                     "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass")["task"]["id"]
                path = state / bad_task / "task.json"
                record = json.loads(path.read_text())
                record["slug"] = bad_slug
                path.write_text(json.dumps(record))
                before = path.read_text()
                self.call("attempt", bad_task, "--profile", "dev", "--kind", "codex",
                          "--model", "default", "--reason", "Must refuse", ok=False)
                self.assertEqual(path.read_text(), before)
                self.assertEqual(self.call("show", bad_task)["task"]["attempts"], [])

    def test_worker_name_reuse_keeps_name_and_legacy_task_persists_derived_slug(self):
        first = self.attempt()
        self.assertEqual(first["agent"], f"cos-a-topic-{self.task[:8]}-1")
        self.update("reviewing")
        self.update("retry")
        reused = self.call("attempt", self.task, "--profile", "dev", "--kind", "codex",
                           "--model", "default", "--reason", "Reuse keeps name", "--reuse-agent")["attempt"]
        self.assertEqual(reused["agent"], first["agent"])
        self.assertEqual(reused["number"], 2)

        # Legacy task without slug gets a derived slug persisted on its next attempt.
        legacy_id = self.call("new", "--owner", self.OWNER, "--topic", "2026 audit",
                              "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass")["task"]["id"]
        legacy_path = Path(self.env["COS_STATE_DIR"]) / legacy_id / "task.json"
        record = json.loads(legacy_path.read_text())
        record.pop("slug")
        legacy_path.write_text(json.dumps(record))
        self.assertNotIn("slug", self.call("show", legacy_id)["task"])
        legacy_attempt = self.call("attempt", legacy_id, "--profile", "dev", "--kind", "codex",
                                   "--model", "default", "--reason", "Legacy task")["attempt"]
        self.assertEqual(legacy_attempt["agent"], f"cos-audit-{legacy_id[:8]}-1")
        self.assertEqual(self.call("show", legacy_id)["task"]["slug"], "audit")

        # Legacy task with an existing 16-hex worker name keeps that name on reuse and persists slug.
        legacy_reuse = self.call("new", "--owner", self.OWNER, "--topic", "Legacy reuse",
                                 "--cwd", self.tmp.name, "--scope", "Local", "--acceptance", "Pass")["task"]["id"]
        self.call("attempt", legacy_reuse, "--profile", "dev", "--kind", "codex",
                  "--model", "default", "--reason", "First")
        self.call("bind", legacy_reuse, "--pane", "w1:p2")
        self.call("update", legacy_reuse, "--state", "reviewing", "--note", "r", "--evidence", "e")
        self.call("update", legacy_reuse, "--state", "retry", "--note", "r", "--evidence", "e")
        reuse_path = Path(self.env["COS_STATE_DIR"]) / legacy_reuse / "task.json"
        record = json.loads(reuse_path.read_text())
        record.pop("slug")
        record["attempts"][0]["agent"] = f"cos-{legacy_reuse}-1"
        reuse_path.write_text(json.dumps(record))
        kept = self.call("attempt", legacy_reuse, "--profile", "dev", "--kind", "codex",
                         "--model", "default", "--reason", "Reuse legacy", "--reuse-agent")["attempt"]
        self.assertEqual(kept["agent"], f"cos-{legacy_reuse}-1")
        self.assertEqual(self.call("show", legacy_reuse)["task"]["slug"], "legacy-reuse")


class RemoteHcObserveTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.owner='hc:fixture#t1'
        import tasks
        self.ledger=tasks

    def run_ledger(self,*argv):
        if argv[0] == 'new':
            argv += tuple(legacy_new_args(self.root, argv[argv.index('--owner') + 1]))
        return self.ledger.run(self.ledger.parser().parse_args(argv),self.root)

    def fixture(self,kind='codex',pane='ab12cd34ef/t57',route='hc',cwd='/srv/remote/task'):
        # Historical remote observations are loaded as old ledger data; they do
        # not authorize creating or resuming a new remote Codex process.
        source = (Path(__file__).parent.parent / 'evals/blocked-on-dialog/files/state/9911feddbe744168/task.json')
        old = json.loads(source.read_text())
        task = uuid.uuid4().hex[:16]
        old.update(id=task, owner=self.owner, cwd=str(self.root), state='starting')
        attempt = old['attempts'][0]
        attempt.update(kind=kind, model='model', requested_model='model', effort='low', route=route,
                       pane=pane, execution_context={'execution_cwd': str(self.root)})
        self.ledger.save_task(self.root, old)
        session='11111111-1111-1111-1111-111111111111'
        prompt='Read the remote brief.'
        if kind=='codex':
            path=self.root/('rollout-fixture-'+session+'.jsonl')
            records=[dict(type='session_meta',payload=dict(id=session,cwd=cwd)),
                dict(type='event_msg',payload=dict(type='item_completed',item=dict(type='UserMessage',
                    content=[dict(type='text',text=prompt)]))),
                dict(type='turn_context',timestamp='2100-01-01T00:00:00Z',payload=dict(model='model',effort='low'))]
        else:
            path=self.root/(session+'.jsonl')
            records=[dict(type='user',sessionId=session,cwd=cwd,message=dict(content=prompt)),
                dict(type='assistant',sessionId=session,timestamp='2100-01-01T00:00:00Z',
                    message=dict(model='model'),effort='low')]
        path.write_text('\n'.join(json.dumps(r) for r in records)+'\n')
        return task,path,prompt

    def observe(self,task,path,prompt,cwd='/srv/remote/task'):
        argv=['observe',task,'--owner',self.owner,'--transcript',str(path),'--launch-prompt',prompt]
        if cwd is not None: argv+=['--remote-cwd',cwd]
        try:
            return self.run_ledger(*argv)
        except ValueError as error:
            return {'refused':str(error)}

    def test_hc_remote_branch_and_exact_start_cwd(self):
        for kind in ['claude','codex']:
            with self.subTest(kind=kind):
                task,path,prompt=self.fixture(kind)
                result=self.observe(task,path,prompt)
                self.assertEqual(result.get('observed'),dict(model='model',effort='low'),result)
                current=self.ledger.read_task(self.root,task)['attempts'][-1]
                self.assertEqual(current['observed_remote_cwd'],'/srv/remote/task')
                self.assertEqual(current['observed_session'],'11111111-1111-1111-1111-111111111111')
                # A local descendant check must never stand in for remote equality.
                failed=self.observe(task,path,prompt,'/srv/remote')
                self.assertIn('refused',failed)
                current=self.ledger.read_task(self.root,task)['attempts'][-1]
                self.assertIsNone(current['observed_model'])
                self.assertIsNone(current['observed_effort'])
                self.assertIsNone(current.get('observed_remote_cwd'))
                self.assertIn('refused',self.observe(task,path,prompt,None))

    def test_remote_hc_binding_is_explicit_and_herdr1_is_preserved(self):
        for pane in ['t57','ab12cd34ef/not-a-terminal','ab12cd34ef/t57/extra','/t57','machine:id#w1:p1']:
            task,path,prompt=self.fixture(pane=pane)
            self.assertIn('machine-qualified',self.observe(task,path,prompt)['refused'])
        task,path,prompt=self.fixture(route='herdr1',pane='machine:id#w1:p1')
        self.assertEqual(self.observe(task,path,prompt).get('observed'),dict(model='model',effort='low'))
        task,path,prompt=self.fixture()
        for cwd in ['relative','/srv/remote/../task','/']:
            self.assertIn('normalized absolute POSIX',self.observe(task,path,prompt,cwd)['refused'])


# Moved verbatim from the retired Method measurement tests (pstack purpose routing).
HERE = Path(__file__).resolve().parent


class DocumentTest(unittest.TestCase):
    def test_dispatch_names_the_owner_merge_window(self):
        """pr3-docs-02, pr3-ledger-1, pr3-ledger-4"""
        # The Merging section moved from dispatch.md to ledger.md in #1386.
        path = HERE.parent / "references" / "ledger.md"
        # test_agy_dispatch.FixtureMigrationTest forbids skips in this file, so a
        # missing ledger.md fails here instead of skipping as it did before the move.
        self.assertTrue(path.is_file(), "references/ledger.md is not next to the scripts")
        text = " ".join(path.read_text(encoding="utf-8").split())
        self.assertIn("An owner record (`--by owner`) is not bound by the 10-minute window", text)
        self.assertIn("run the same command again with `--deleted-branch`", text)


if __name__ == "__main__":
    unittest.main()
