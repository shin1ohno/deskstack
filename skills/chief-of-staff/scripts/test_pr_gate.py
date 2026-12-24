"""PR window gate: open refusals, guard merge/close paths, sweep, and the mutations that must fail.

Every gh and git call goes to an injected runner and every time to an injected clock; GitHub is never
contacted. The ledger is real: tasks.run under a temporary COS_STATE_DIR.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import ledger_store
import pr_gate
import tasks

SCRIPTS = Path(__file__).resolve().parent
OWNER = "controller"
REPO = "o/r"
SHA = "a" * 40
OTHER_SHA = "b" * 40
MERGE_SHA = "c" * 40
START = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc).timestamp()
GREEN_AT = 420
SLOW_GREEN_AT = 900  # syntax-check took about 9 minutes on the M7 pull requests (owner decision 2026-12-12)
MUTATION_ROWS = []


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_run(name, status, conclusion, started):
    """The CheckRun shape of `gh pr view --json statusCheckRollup` (sample: PR 1406)."""
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "startedAt": stamp(started), "completedAt": stamp(started + 1) if status == "COMPLETED" else
            "0001-01-01T00:00:00Z", "workflowName": "Test Setup Scripts"}


def checks_green_at(green_at, extra=()):
    """Queued with an empty conclusion for 30 s, running until green_at, then SUCCESS."""
    def rollup(pr, now):
        age = now - pr["created"]
        rows = [check_run("supply-chain", "COMPLETED", "SUCCESS", pr["created"] + 5)]
        if age < 30:
            rows.append(check_run("syntax-check", "QUEUED", "", pr["created"] + 1))
        elif green_at is None or age < green_at:
            rows.append(check_run("syntax-check", "IN_PROGRESS", "", pr["created"] + 30))
        else:
            rows.append(check_run("syntax-check", "COMPLETED", "SUCCESS", pr["created"] + 30))
        return rows + [row(pr, now) for row in extra]
    return rollup


def no_checks(pr, now):
    """No required check reported on the head: the 10-minute window holds."""
    return []


def checks_red_at(red_at):
    """supply-chain green; syntax-check running until red_at, then FAILURE."""
    def rollup(pr, now):
        rows = [check_run("supply-chain", "COMPLETED", "SUCCESS", pr["created"] + 5)]
        if now - pr["created"] < red_at:
            return rows + [check_run("syntax-check", "IN_PROGRESS", "", pr["created"] + 30)]
        return rows + [check_run("syntax-check", "COMPLETED", "FAILURE", pr["created"] + 30)]
    return rollup


def verdict_after(shards_end):
    """syntax-check is the verdict of fleet-pin: it does not exist until fleet-pin ends (None: never)."""
    def rollup(pr, now):
        rows = [check_run("supply-chain", "COMPLETED", "SUCCESS", pr["created"] + 5)]
        if shards_end is None or now - pr["created"] < shards_end:
            return rows + [check_run("fleet-pin", "IN_PROGRESS", "", pr["created"] + 30)]
        return rows + [check_run("fleet-pin", "COMPLETED", "SUCCESS", pr["created"] + 30),
                       check_run("syntax-check", "COMPLETED", "SUCCESS", pr["created"] + shards_end)]
    return rollup


def verdict_created_late(shards_end, verdict_at):
    """verdict_after, with the moment between the two jobs: fleet-pin ended at shards_end and nothing runs until
    GitHub creates syntax-check at verdict_at (None: never)."""
    def rollup(pr, now):
        rows = [check_run("supply-chain", "COMPLETED", "SUCCESS", pr["created"] + 5)]
        if now - pr["created"] < shards_end:
            return rows + [check_run("fleet-pin", "IN_PROGRESS", "", pr["created"] + 30)]
        rows.append(dict(check_run("fleet-pin", "COMPLETED", "SUCCESS", pr["created"] + 30),
                         completedAt=stamp(pr["created"] + shards_end)))
        if verdict_at is not None and now - pr["created"] >= verdict_at:
            rows.append(check_run("syntax-check", "COMPLETED", "SUCCESS", pr["created"] + verdict_at))
        return rows
    return rollup


class FakeEnv:
    """gh/git runner, clock and spawner; GitHub state is a dict per pull request number."""

    def __init__(self, clock=START):
        self.clock = clock
        self.calls = []
        self.prs = {}
        self.spawned = []
        self.merge_result = None
        self.ls_remote = SHA
        self.merge_tree = 0
        self.diff = ["cookbooks/x.rb"]
        self.default = "main"
        self.open_for_branch = []
        self.ci_walls = [420]
        self.close_failures = 0
        self.create_head = SHA
        self.unreadable = set()
        self.rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "syntax-check", "integration_id": 15368},
            {"context": "supply-chain", "integration_id": 15368}]}}]

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += seconds

    def spawn(self, argv, log, cwd):
        self.spawned.append((argv, log, cwd))
        return 4242

    def add_pr(self, number, created=None, head=SHA, branch="fix/x", checks=None, title="Gate fixture", **more):
        pr = {"number": number, "created": self.clock if created is None else created, "head": head,
              "branch": branch, "state": "OPEN", "isDraft": False, "mergeStateStatus": "CLEAN", "title": title,
              "checks": checks or no_checks, "files": [], "events": [], "merge": None}
        pr.update(more)
        self.prs[number] = pr
        return pr

    def at(self, number, offset, **changes):
        """From created + offset on, the pull request has these fields."""
        self.prs[number]["events"].append((offset, changes))

    def current(self, number):
        pr = self.prs[number]
        for offset, changes in pr["events"]:
            if self.clock - pr["created"] >= offset:
                pr.update(changes)
        pr["events"] = [(o, c) for o, c in pr["events"] if self.clock - pr["created"] < o]
        return pr

    def calls_of(self, *prefix):
        return [(at, argv) for at, argv in self.calls if argv[:len(prefix)] == list(prefix)]

    def run(self, argv, cwd=None, timeout=None):
        self.calls.append((self.clock, list(argv)))
        if argv[0] == "git":
            command = argv[3]
            if command == "fetch":
                return 0, "", ""
            if command == "ls-remote":
                return 0, ("%s\t%s\n" % (self.ls_remote, argv[-1])) if self.ls_remote else "", ""
            if command == "merge-tree":
                return self.merge_tree, "", "CONFLICT" if self.merge_tree else ""
            if command == "diff":
                return 0, "".join(name + "\n" for name in self.diff), ""
        if argv[:3] == ["gh", "repo", "view"]:
            return 0, json.dumps({"nameWithOwner": REPO, "defaultBranchRef": {"name": self.default}}), ""
        if argv[:2] == ["gh", "api"]:
            if argv[2].startswith("repos/%s/rules/branches/" % REPO):
                return 0, json.dumps(self.rules), ""
            if argv[2].startswith("repos/%s/git/ref/heads/" % REPO):
                branch = argv[2].split("/heads/", 1)[1]
                live = any(p["branch"] == branch and p["state"] != "MERGED" for p in self.prs.values())
                return (0, "{}", "") if live else (1, "", "gh: Not Found (HTTP 404)")
        if argv[:3] == ["gh", "run", "list"]:
            return 0, json.dumps([{"databaseId": i, "createdAt": stamp(START + 3600 * i)} for i in range(20)]), ""
        if argv[:3] == ["gh", "run", "view"]:
            run = int(argv[3])
            wall = self.ci_walls[run % len(self.ci_walls)]
            return 0, json.dumps({"jobs": [
                {"name": "syntax-check", "completedAt": stamp(START + 3600 * run + wall)},
                {"name": "supply-chain", "completedAt": stamp(START + 3600 * run + 20)},
                {"name": "test-macos", "completedAt": stamp(START + 3600 * run + 2000)}]}), ""
        if argv[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(self.open_for_branch), ""
        if argv[:3] == ["gh", "pr", "create"]:
            number = 7
            self.add_pr(number, branch=argv[argv.index("--head") + 1], title=argv[argv.index("--title") + 1],
                        head=self.create_head)
            return 0, "https://github.com/%s/pull/%d\n" % (REPO, number), ""
        number = int(argv[3])
        if number not in self.prs:
            return 1, "", "no pull request"
        pr = self.current(number)
        if argv[:3] == ["gh", "pr", "view"] and number in self.unreadable:
            return 1, "", "HTTP 502"
        if argv[:3] == ["gh", "pr", "view"]:
            data = {"state": pr["state"], "number": number, "url": "https://github.com/%s/pull/%d" % (REPO, number),
                    "title": pr["title"], "createdAt": stamp(pr["created"]), "headRefOid": pr["head"],
                    "headRefName": pr["branch"], "baseRefName": "main", "isDraft": pr["isDraft"],
                    "mergeStateStatus": pr["mergeStateStatus"], "mergeCommit": pr["merge"],
                    "statusCheckRollup": pr["checks"](pr, self.clock),
                    "files": [{"path": path, "additions": 1, "deletions": 0} for path in pr["files"]]}
            return 0, json.dumps(data), ""
        if argv[:3] == ["gh", "pr", "merge"]:
            if self.merge_result is not None:
                code, merged = self.merge_result
                if merged:
                    pr.update(state="MERGED", merge={"oid": MERGE_SHA})
                return code, "", "merge refused"
            if argv[argv.index("--match-head-commit") + 1] != pr["head"]:
                return 1, "", "head moved"
            pr.update(state="MERGED", merge={"oid": MERGE_SHA})
            return 0, "", ""
        if argv[:3] == ["gh", "pr", "close"]:
            if self.close_failures:
                self.close_failures -= 1
                return 1, "", "HTTP 502"
            if pr["state"] != "OPEN":
                return 1, "", "not open"
            pr["state"] = "CLOSED"
            return 0, "", ""
        raise AssertionError("unexpected call %r" % (argv,))


class GateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir(mode=0o700)
        patcher = mock.patch.dict(os.environ, {"COS_STATE_DIR": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.auth = Path(self.tmp.name) / "cos-merge-authorization.md"
        self.auth.write_text("owner authorization fixture\n")
        self.task = self.new_task()

    def new_task(self, owner=OWNER):
        source = self.root / ("brief-%s.txt" % os.urandom(4).hex())
        source.write_text("owner brief fixture " + source.name)
        receipt = self.root / (source.stem + ".json")
        receipt.write_text(json.dumps({
            "schema": "owner-request-v1", "controller_owner": owner, "request_key": source.stem,
            "action_id": "action-1", "source_kind": "controller-brief", "source_path": str(source),
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "source_locator": "whole-file"}))
        args = tasks.parser().parse_args([
            "new", "--owner", owner, "--topic", "fixture", "--cwd", self.tmp.name, "--scope", "fixture",
            "--acceptance", "check", "--linear-waiver", "fixture", "--quota-policy", "auto-v1",
            "--owner-request-ref", str(receipt), "--action-id", "action-1", "--workspace-mode", "no_repository"])
        return tasks.run(args, self.root)["task"]["id"]

    def arm(self, env, number, merge_mode="controller", also=(), task=None, deadline=None, head=SHA, branch="fix/x"):
        """Record a pull request as `open` does: createdAt + 600 s is its deadline."""
        pr = env.prs[number]
        argv = ["pr", task or self.task, "--owner", OWNER, "--url", "https://github.com/%s/pull/%d" % (REPO, number),
                "--head", head, "--branch", branch, "--merge-mode", merge_mode, "--deadline-at",
                deadline or stamp(pr["created"] + 600)]
        if merge_mode == "controller":
            argv += ["--authorization", str(self.auth)]
        for check in also:
            argv += ["--also-require", check]
        pr_gate.ledger(argv)

    def entry(self, number, task=None):
        task = tasks.read_task(self.root, task or self.task)
        return next(e for e in task["pr"] if e["number"] == number)

    def events(self, owner=OWNER):
        path = self.root / "watchers" / (pr_gate.owner_key(owner) + ".pr-events.jsonl")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def run_guard(self, env, gate=pr_gate, number=7):
        out = io.StringIO()
        code = gate.guard(env, self.task, "https://github.com/%s/pull/%d" % (REPO, number), out=out)
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def open_args(self, *extra, authorization=True):
        body = Path(self.tmp.name) / "body.md"
        body.write_text("## Summary\n")
        argv = ["open", self.task, "--owner", OWNER, "--repo-dir", self.tmp.name, "--branch", "fix/x", "--sha", SHA,
                "--title", "chief-of-staff: gate fixture", "--body-file", str(body)]
        if authorization:
            argv += ["--authorization", str(self.auth)]
        return pr_gate.parser().parse_args(argv + list(extra))

    # Scenarios shared with the mutation test: each takes the gate module under test.

    def scenario_deadline(self, gate):
        env = FakeEnv()
        env.add_pr(7, checks=no_checks)
        self.arm(env, 7)
        code, _lines = self.run_guard(env, gate)
        self.assertEqual(code, 0)
        closes = env.calls_of("gh", "pr", "close")
        self.assertEqual(len(closes), 1)
        at, argv = closes[0]
        self.assertTrue(570 <= at - START < 585, at - START)
        self.assertNotIn("--delete-branch", argv)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        closed = self.entry(7)["closed"]
        self.assertEqual((closed["reason"], closed["head"]), ("deadline", SHA))
        self.assertEqual(self.events()[-1]["reason"], "deadline")

    def scenario_sweep(self, gate):
        env = FakeEnv(START + 1200)
        env.add_pr(7, created=START)
        env.add_pr(8, created=START + 1000, branch="fix/fresh")
        env.add_pr(9, created=START)
        self.arm(env, 7)
        self.arm(env, 8, branch="fix/fresh")
        pr_gate.ledger(["pr", self.task, "--owner", OWNER, "--url", "https://github.com/%s/pull/9" % REPO])
        result = gate.sweep(env, OWNER)
        self.assertEqual([(a["action"], a["url"].rsplit("/", 1)[1], a.get("reason")) for a in result["actions"]],
                         [("closed", "7", "deadline")])
        self.assertEqual(self.entry(7)["closed"]["reason"], "deadline")
        self.assertNotIn("closed", self.entry(8))
        self.assertNotIn("closed", self.entry(9))
        self.assertEqual(env.prs[8]["state"], "OPEN")
        self.assertEqual(env.prs[9]["state"], "OPEN")
        before = len(env.calls)
        self.assertEqual(gate.sweep(env, OWNER), {"actions": []})
        self.assertEqual(len(env.calls), before)


    def scenario_extended_merge(self, gate):
        """A required check still running at T+9:30 keeps the pull request open; it merges at green (T+15:00)."""
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(SLOW_GREEN_AT))
        self.arm(env, 7)
        code, lines = self.run_guard(env, gate)
        self.assertEqual(code, 0)
        self.assertEqual(env.calls_of("gh", "pr", "close"), [])
        (at, _argv), = env.calls_of("gh", "pr", "merge")
        self.assertEqual(at - START, SLOW_GREEN_AT)
        self.assertIn("checks, window extended", [line.get("why") for line in lines])
        merge = self.entry(7)["merge"]
        self.assertEqual((merge["sha"], merge["by"]), (MERGE_SHA, "controller"))
        self.assertEqual(self.events()[-1]["action"], "merged")

    def scenario_late_verdict(self, gate):
        """A required check that does not exist while the jobs it waits for run keeps the pull request open."""
        env = FakeEnv()
        env.add_pr(7, checks=verdict_after(SLOW_GREEN_AT))
        self.arm(env, 7)
        code, _lines = self.run_guard(env, gate)
        self.assertEqual(code, 0)
        self.assertEqual(env.calls_of("gh", "pr", "close"), [])
        (at, _argv), = env.calls_of("gh", "pr", "merge")
        self.assertEqual(at - START, SLOW_GREEN_AT)

    def scenario_verdict_not_created_yet(self, gate):
        """A poll after the last job ended and before GitHub created the verdict does not close the pull request."""
        env = FakeEnv()
        env.add_pr(7, checks=verdict_created_late(SLOW_GREEN_AT, SLOW_GREEN_AT + 1))
        self.arm(env, 7)
        code, _lines = self.run_guard(env, gate)
        self.assertEqual(code, 0)
        self.assertEqual(env.calls_of("gh", "pr", "close"), [])
        (at, _argv), = env.calls_of("gh", "pr", "merge")
        self.assertEqual(at - START, SLOW_GREEN_AT + 15)

    def scenario_cap(self, gate):
        """Checks that never finish: open past T+9:30, closed at the 25-minute cap (T+24:30), branch kept."""
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(None))
        self.arm(env, 7)
        code, _lines = self.run_guard(env, gate)
        self.assertEqual(code, 0)
        (at, argv), = env.calls_of("gh", "pr", "close")
        self.assertTrue(1470 <= at - START < 1485, at - START)
        self.assertNotIn("--delete-branch", argv)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["closed"]["reason"], "deadline")

    def scenario_sweep_extended(self, gate):
        """The sweep (run each controller wake) leaves an extended pull request open and closes it at the cap."""
        env = FakeEnv(START + 720)
        env.add_pr(7, created=START, checks=checks_green_at(None))
        env.add_pr(8, created=START, branch="fix/quiet")
        self.arm(env, 7)
        self.arm(env, 8, branch="fix/quiet")
        result = gate.sweep(env, OWNER)
        self.assertEqual([(a["action"], a["url"].rsplit("/", 1)[1], a.get("reason")) for a in result["actions"]],
                         [("closed", "8", "deadline")])
        self.assertEqual(env.prs[7]["state"], "OPEN")
        self.assertNotIn("closed", self.entry(7))
        env.clock = START + 1469
        self.assertEqual(gate.sweep(env, OWNER), {"actions": []})
        env.clock = START + 1470
        result = gate.sweep(env, OWNER)
        self.assertEqual([(a["action"], a["url"].rsplit("/", 1)[1], a.get("reason")) for a in result["actions"]],
                         [("closed", "7", "deadline")])
        self.assertEqual(env.prs[7]["state"], "CLOSED")

    def scenario_authorization_removed(self, gate):
        """The owner withdraws the merge authorization after open: the guard never merges."""
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT))
        self.arm(env, 7)
        self.auth.unlink()
        code, lines = self.run_guard(env, gate)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertIn("authorization file missing", [line.get("why") for line in lines])
        self.assertEqual(self.entry(7)["closed"]["reason"], "deadline")

    def scenario_blocked_with_green_checks(self, gate):
        """Green checks but GitHub reports BLOCKED: wait, no merge call, close at the deadline."""
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT), mergeStateStatus="BLOCKED")
        self.arm(env, 7)
        self.run_guard(env, gate)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["closed"]["reason"], "deadline")

    def scenario_close_fails_once(self, gate):
        """A refused gh pr close records nothing; the guard retries and records only a CLOSED readback."""
        env = FakeEnv()
        env.add_pr(7, checks=no_checks)
        env.close_failures = 1
        self.arm(env, 7)
        code, _lines = self.run_guard(env, gate)
        self.assertEqual(code, 0)
        closes = [at - START for at, _ in env.calls_of("gh", "pr", "close")]
        self.assertEqual(closes, [570, 585])
        self.assertEqual(env.prs[7]["state"], "CLOSED")
        self.assertEqual(self.entry(7)["closed"]["at"], "2026-12-08T06:09:45+00:00")

    def scenario_head_moves_before_create(self, gate):
        """A push lands between ls-remote and gh pr create: the entry keeps the reviewed SHA, so the guard closes
        the pull request instead of merging the unreviewed head."""
        env = FakeEnv()
        env.create_head = OTHER_SHA
        gate.open_pr(env, self.open_args())
        self.assertEqual(self.entry(7)["head"], SHA)
        env.at(7, 0, checks=checks_green_at(0))
        self.run_guard(env, gate)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["closed"]["reason"], "head-changed")

    def scenario_ledger_refuses_in_open(self, gate):
        """tasks.py pr refuses inside open: the new pull request is closed at once, nothing is spawned."""
        env = FakeEnv()
        real = gate.ledger

        def refusing(argv):
            if argv[0] == "pr":
                raise ValueError("ledger refused")
            return real(argv)
        with mock.patch.object(gate, "ledger", refusing):
            with self.assertRaisesRegex(ValueError, "ledger record failed, pull request closed"):
                gate.open_pr(env, self.open_args())
        self.assertEqual(env.prs[7]["state"], "CLOSED")
        self.assertEqual(env.spawned, [])

    def scenario_readback_fails_in_open(self, gate):
        """N1: gh pr create succeeded but the readback failed: close it rather than leave it untracked."""
        env = FakeEnv()
        env.unreadable.add(7)
        with self.assertRaisesRegex(ValueError, "cannot read it back; closed it"):
            gate.open_pr(env, self.open_args())
        self.assertEqual(env.prs[7]["state"], "CLOSED")
        self.assertNotIn("pr", tasks.read_task(self.root, self.task))
        self.assertEqual(env.spawned, [])

    def scenario_status_contexts(self, gate):
        """Commit-status contexts: PENDING and EXPECTED wait, ERROR and FAILURE are red, SUCCESS is green."""
        required = {"syntax-check", "supply-chain"}
        base = [check_run("supply-chain", "COMPLETED", "SUCCESS", START)]
        for state, expected in (("PENDING", "pending"), ("EXPECTED", "pending"), ("ERROR", "red"),
                                ("FAILURE", "red"), ("SUCCESS", "green")):
            rollup = base + [{"__typename": "StatusContext", "context": "syntax-check", "state": state,
                              "startedAt": stamp(START)}]
            self.assertEqual(gate.check_state(rollup, required), expected, state)

    def scenario_owner_mode_with_authorization(self, gate):
        """Owner mode never merges, even when an authorization file is recorded and the checks are green."""
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT))
        pr_gate.ledger(["pr", self.task, "--owner", OWNER, "--url", "https://github.com/%s/pull/7" % REPO,
                        "--head", SHA, "--branch", "fix/x", "--merge-mode", "owner", "--authorization",
                        str(self.auth), "--deadline-at", stamp(START + 600)])
        self.run_guard(env, gate)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["closed"]["reason"], "owner-window")

    def scenario_external_close(self, gate):
        """N2: a pull request closed outside the gate is recorded `external` and leaves the armed set."""
        env = FakeEnv(START + 1200)
        env.add_pr(7, created=START, state="CLOSED")
        self.arm(env, 7)
        result = gate.sweep(env, OWNER)
        self.assertEqual([(a["action"], a["reason"]) for a in result["actions"]], [("closed", "external")])
        self.assertEqual(self.entry(7)["closed"]["reason"], "external")
        before = len(env.calls)
        self.assertEqual(gate.sweep(env, OWNER), {"actions": []})
        self.assertEqual(len(env.calls), before)
        env = FakeEnv()
        env.add_pr(8, branch="fix/y")
        env.at(8, 120, state="CLOSED")
        self.arm(env, 8, branch="fix/y")
        code, _lines = self.run_guard(env, gate, number=8)
        self.assertEqual(code, 0)
        self.assertEqual(self.entry(8)["closed"]["reason"], "external")
        self.assertEqual(self.events()[-1]["reason"], "external")


    def scenario_no_required_check(self, gate):
        """No rule and no --also-require names a check: the gate could never merge, so nothing is created."""
        for rules in ([], [{"type": "deletion"}],
                      [{"type": "required_status_checks", "parameters": {"required_status_checks": []}}]):
            for extra in ((), ("--also-require", ""), ("--merge-mode", "owner")):
                env = FakeEnv()
                env.rules = rules
                refusal = None
                try:
                    gate.open_pr(env, self.open_args(*extra))
                except gate.Refused as error:
                    refusal = str(error)
                self.assertEqual(env.calls_of("gh", "pr", "create"), [], "a pull request was created")
                self.assertIn("--also-require", refusal)
                self.assertNotIn("pr", tasks.read_task(self.root, self.task))


class OpenTest(GateCase):
    def assert_refused(self, env, args, message):
        with self.assertRaisesRegex(pr_gate.Refused, message):
            pr_gate.open_pr(env, args)
        self.assertEqual(env.calls_of("gh", "pr", "create"), [])
        self.assertNotIn("pr", tasks.read_task(self.root, self.task))

    def test_open_refuses_an_unpushed_or_different_head(self):
        env = FakeEnv()
        env.ls_remote = None
        self.assert_refused(env, self.open_args(), "is not pushed to origin")
        env = FakeEnv()
        env.ls_remote = OTHER_SHA
        self.assert_refused(env, self.open_args(), "the pushed head of fix/x is %s, not --sha %s" % (OTHER_SHA, SHA))

    def test_open_refuses_a_branch_that_does_not_merge_cleanly(self):
        env = FakeEnv()
        env.merge_tree = 1
        self.assert_refused(env, self.open_args(), "does not merge cleanly with origin/main")
        self.assertEqual(env.calls_of("git", "-C", self.tmp.name, "merge-tree")[0][1][-2:], ["origin/main", SHA])

    def test_open_refuses_a_file_overlap_with_an_open_cos_pull_request(self):
        other = self.new_task()
        env = FakeEnv()
        env.add_pr(5, branch="fix/other", files=["docs/a.md", "cookbooks/x.rb"])
        pr_gate.ledger(["pr", other, "--owner", OWNER, "--url", "https://github.com/%s/pull/5" % REPO])
        self.assert_refused(env, self.open_args(),
                            "overlaps open Chief of Staff pull request https://github.com/o/r/pull/5 \\(task %s\\) "
                            "in cookbooks/x.rb" % other)
        env.prs[5]["files"] = ["docs/a.md"]
        self.assertEqual(pr_gate.open_pr(env, self.open_args())["number"], 7)

    def test_open_ignores_a_closed_overlapping_pull_request(self):
        other = self.new_task()
        env = FakeEnv()
        env.add_pr(5, branch="fix/other", files=["cookbooks/x.rb"], state="CLOSED")
        pr_gate.ledger(["pr", other, "--owner", OWNER, "--url", "https://github.com/%s/pull/5" % REPO])
        self.assertEqual(pr_gate.open_pr(env, self.open_args())["number"], 7)

    def test_open_refuses_when_no_check_is_required(self):
        self.scenario_no_required_check(pr_gate)

    def test_open_refuses_when_the_required_checks_cannot_be_read(self):
        env = FakeEnv()
        env.rules = None
        self.assert_refused(env, self.open_args("--also-require", "role-equivalence"),
                            "cannot read the required checks of main")

    def test_open_accepts_a_check_that_only_the_task_requires(self):
        env = FakeEnv()
        env.rules = []
        self.assertEqual(pr_gate.open_pr(env, self.open_args("--also-require", "role-equivalence"))["number"], 7)
        self.assertEqual(self.entry(7)["also_require"], ["role-equivalence"])

    def test_open_refuses_other_preflight_failures(self):
        self.assert_refused(FakeEnv(), self.open_args("--base", "dev"), "is not the default branch main")
        self.assert_refused(FakeEnv(), self.open_args(authorization=False), "existing merge authorization file")
        missing = pr_gate.parser().parse_args(["open", self.task, "--owner", OWNER, "--repo-dir", self.tmp.name,
                                               "--branch", "fix/x", "--sha", SHA, "--title", "t", "--body-file", "b",
                                               "--authorization", self.tmp.name + "/absent.md"])
        self.assert_refused(FakeEnv(), missing, "existing merge authorization file")
        env = FakeEnv()
        env.open_for_branch = [{"url": "https://github.com/o/r/pull/3"}]
        self.assert_refused(env, self.open_args(), "already open for fix/x")
        self.assert_refused(FakeEnv(), self.open_args("--owner", "someone-else"), "belongs to another controller")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
            pr_gate.parser().parse_args(["open", self.task, "--owner", OWNER, "--repo-dir", ".", "--branch", "b",
                                         "--sha", SHA, "--title", "t", "--body-file", "b", "--draft"])

    def test_open_creates_a_ready_pull_request_records_its_deadline_and_starts_the_guard(self):
        env = FakeEnv()
        result = pr_gate.open_pr(env, self.open_args("--also-require", "role-equivalence"))
        (_, create), = env.calls_of("gh", "pr", "create")
        self.assertNotIn("--draft", create)
        self.assertEqual(create[create.index("--base") + 1], "main")
        entry = self.entry(7)
        self.assertEqual({k: entry[k] for k in ("head", "branch", "deadline_at", "merge_mode", "also_require")},
                         {"head": SHA, "branch": "fix/x", "deadline_at": "2026-12-08T06:10:00+00:00",
                          "merge_mode": "controller", "also_require": ["role-equivalence"]})
        self.assertEqual(result["close_by"], "2026-12-08T06:09:30+00:00")
        self.assertEqual(result["cap_close_by"], "2026-12-08T06:24:30+00:00")
        (argv, log, cwd), = env.spawned
        self.assertEqual(argv[1:], [str(SCRIPTS / "pr_gate.py"), "guard", self.task, "--url",
                                    "https://github.com/o/r/pull/7"])
        self.assertEqual((Path(log).name, cwd), ("pr-gate-7.log", str(self.root / self.task)))
        self.assertEqual((self.root / self.task / "pr-gate-7.pid").read_text(), "4242\n")


class GuardTest(GateCase):
    def test_guard_merges_as_soon_as_every_required_check_is_completed_and_successful(self):
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT), title="chief-of-staff: gate fixture")
        self.arm(env, 7)
        code, lines = self.run_guard(env)
        self.assertEqual(code, 0)
        (at, argv), = env.calls_of("gh", "pr", "merge")
        self.assertEqual(at - START, GREEN_AT)
        self.assertEqual(argv, ["gh", "pr", "merge", "7", "--repo", REPO, "--squash", "--subject",
                                "chief-of-staff: gate fixture (#7)", "--match-head-commit", SHA, "--delete-branch"])
        self.assertEqual([line["why"] for line in lines[:3]], ["checks", "checks", "checks"])
        merge = self.entry(7)["merge"]
        self.assertEqual((merge["sha"], merge["by"], merge["deleted_branch"]), (MERGE_SHA, "controller", True))
        self.assertEqual(env.calls_of("gh", "pr", "close"), [])
        self.assertEqual(self.events()[-1]["action"], "merged")

    def test_a_queued_check_with_an_empty_conclusion_is_pending_not_done(self):
        required = {"syntax-check", "supply-chain"}
        queued = [check_run("supply-chain", "COMPLETED", "SUCCESS", START),
                  check_run("syntax-check", "QUEUED", "", START)]
        self.assertEqual(pr_gate.check_state(queued, required), "pending")
        queued[1]["status"] = "IN_PROGRESS"
        self.assertEqual(pr_gate.check_state(queued, required), "pending")
        queued[1].update(status="COMPLETED", conclusion="SUCCESS")
        self.assertEqual(pr_gate.check_state(queued, required), "green")
        self.assertEqual(pr_gate.check_state(queued[:1], required), "pending")
        self.assertEqual(pr_gate.check_state(queued, set()), "pending")
        rerun = queued + [check_run("syntax-check", "QUEUED", "", START + 60)]
        self.assertEqual(pr_gate.check_state(rerun, required), "pending")
        queued[1]["conclusion"] = "FAILURE"
        self.assertEqual(pr_gate.check_state(queued, required), "red")

    def test_guard_closes_at_the_deadline_with_the_branch_kept(self):
        self.scenario_deadline(pr_gate)

    def test_nothing_is_closed_at_nine_minutes_twenty_nine_seconds(self):
        env = FakeEnv()
        pr = env.add_pr(7)
        self.arm(env, 7)
        entry = self.entry(7)
        _, out, _ = env.run(["gh", "pr", "view", "7", "--repo", REPO, "--json", pr_gate.VIEW_FIELDS])
        view = json.loads(out)
        required = {"syntax-check", "supply-chain"}
        self.assertEqual(pr_gate.decide(view, entry, required, pr["created"] + 569, True), ("wait", "checks"))
        self.assertEqual(pr_gate.decide(view, entry, required, pr["created"] + 570, True), ("close", "deadline"))
        self.assertEqual(pr_gate.decide(view, dict(entry, merge_mode="owner"), required, pr["created"] + 570, True),
                         ("close", "owner-window"))

    def test_pending_checks_past_ten_minutes_keep_the_pull_request_open_until_green(self):
        self.scenario_extended_merge(pr_gate)

    def test_a_verdict_that_waits_for_its_jobs_keeps_the_pull_request_open(self):
        self.scenario_late_verdict(pr_gate)
        env = FakeEnv()
        env.add_pr(8, checks=verdict_after(None), branch="fix/y")
        self.arm(env, 8, branch="fix/y")
        self.run_guard(env, number=8)
        (at, _argv), = env.calls_of("gh", "pr", "close")
        self.assertTrue(1470 <= at - START < 1485, at - START)

    def test_a_verdict_not_created_yet_keeps_the_pull_request_open_for_a_minute(self):
        self.scenario_verdict_not_created_yet(pr_gate)
        env = FakeEnv()
        env.add_pr(8, checks=verdict_created_late(SLOW_GREEN_AT, None), branch="fix/y")
        self.arm(env, 8, branch="fix/y")
        self.run_guard(env, number=8)
        (at, _argv), = env.calls_of("gh", "pr", "close")
        self.assertEqual(at - START, SLOW_GREEN_AT + 60)
        self.assertEqual(self.entry(8)["closed"]["reason"], "deadline")

    def test_a_required_check_failing_in_the_extended_window_closes_at_once(self):
        env = FakeEnv()
        env.add_pr(7, checks=checks_red_at(780))
        self.arm(env, 7)
        code, lines = self.run_guard(env)
        self.assertEqual(code, 0)
        (at, argv), = env.calls_of("gh", "pr", "close")
        self.assertEqual(at - START, 780)
        self.assertNotIn("--delete-branch", argv)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["closed"]["reason"], "red")
        self.assertEqual(self.events()[-1]["reason"], "red")
        self.assertEqual(lines[-1]["why"], "red")

    def test_checks_that_never_finish_close_at_the_twenty_five_minute_cap(self):
        self.scenario_cap(pr_gate)
        env = FakeEnv()
        env.add_pr(8, checks=checks_green_at(None), branch="fix/y")
        self.arm(env, 8, branch="fix/y")
        view = json.loads(env.run(["gh", "pr", "view", "8", "--repo", REPO, "--json", pr_gate.VIEW_FIELDS])[1])
        entry = self.entry(8)
        required = {"syntax-check", "supply-chain"}
        self.assertEqual(pr_gate.decide(view, entry, required, START + 1469, True),
                         ("wait", "checks, window extended"))
        self.assertEqual(pr_gate.decide(view, entry, required, START + 1470, True), ("close", "deadline"))
        self.assertEqual(pr_gate.decide(view, dict(entry, merge_mode="owner"), required, START + 1470, True),
                         ("close", "owner-window"))

    def test_no_reported_required_check_keeps_the_ten_minute_window(self):
        """No check reported, unreadable rules, or the only unfinished check never reported: close at T+9:30.
        The contrast (the same pull request with syntax-check reported running) stays open past T+9:30."""
        cases = (("nothing reported", no_checks, False),
                 ("rules unreadable", checks_green_at(None), True),
                 ("unfinished check never reported", lambda pr, now: checks_green_at(None)(pr, now)[:1], False))
        for number, (label, checks, unreadable) in enumerate(cases, start=21):
            with self.subTest(case=label):
                env = FakeEnv()
                if unreadable:
                    env.rules = None
                env.add_pr(number, checks=checks, branch="fix/%d" % number)
                self.arm(env, number, branch="fix/%d" % number)
                code, _lines = self.run_guard(env, number=number)
                self.assertEqual(code, 0)
                (at, _argv), = env.calls_of("gh", "pr", "close")
                self.assertTrue(570 <= at - START < 585, at - START)
                self.assertEqual(self.entry(number)["closed"]["reason"], "deadline")
        env = FakeEnv()
        env.add_pr(29, checks=checks_green_at(None), branch="fix/29")
        self.arm(env, 29, branch="fix/29")
        self.run_guard(env, number=29)
        (at, _argv), = env.calls_of("gh", "pr", "close")
        self.assertGreaterEqual(at - START, 1470)

    def test_owner_mode_keeps_its_window_open_while_checks_run(self):
        """Owner mode: checks green at T+11:00, the owner merges in the web UI at T+14:00; never closed."""
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(660))
        env.at(7, 840, state="MERGED", merge={"oid": MERGE_SHA})
        self.arm(env, 7, merge_mode="owner")
        code, _lines = self.run_guard(env)
        self.assertEqual(code, 0)
        self.assertEqual(env.calls_of("gh", "pr", "close"), [])
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["merge"]["by"], "owner")

    def test_guard_closes_on_a_failed_required_check(self):
        env = FakeEnv()
        failing = lambda pr, now: check_run("syntax-check", "COMPLETED", "FAILURE", pr["created"] + 30)
        env.add_pr(7, checks=lambda pr, now: checks_green_at(None)(pr, now)[:1] + (
            [failing(pr, now)] if now - pr["created"] >= 180 else
            [check_run("syntax-check", "IN_PROGRESS", "", pr["created"] + 30)]))
        self.arm(env, 7)
        self.run_guard(env)
        (at, argv), = env.calls_of("gh", "pr", "close")
        self.assertEqual(at - START, 180)
        self.assertNotIn("--delete-branch", argv)
        self.assertEqual(self.entry(7)["closed"]["reason"], "red")

    def test_an_advisory_red_check_merges_unless_the_task_requires_it(self):
        advisory = lambda pr, now: check_run("role-equivalence", "COMPLETED", "FAILURE", pr["created"] + 40)
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT, [advisory]), mergeStateStatus="UNSTABLE")
        self.arm(env, 7)
        self.run_guard(env)
        self.assertEqual(self.entry(7)["merge"]["sha"], MERGE_SHA)
        env = FakeEnv()
        env.add_pr(8, checks=checks_green_at(GREEN_AT, [advisory]), mergeStateStatus="UNSTABLE", branch="fix/y")
        self.arm(env, 8, also=["role-equivalence"], branch="fix/y")
        self.run_guard(env, number=8)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(8)["closed"]["reason"], "red")

    def test_guard_closes_on_head_change_conflict_or_draft(self):
        for number, (changes, reason) in enumerate((({"head": OTHER_SHA}, "head-changed"),
                                                   ({"mergeStateStatus": "DIRTY"}, "dirty"),
                                                   ({"isDraft": True}, "draft")), start=11):
            with self.subTest(reason=reason):
                env = FakeEnv()
                env.add_pr(number, checks=checks_green_at(GREEN_AT), branch="fix/%d" % number)
                env.at(number, 60, **changes)
                self.arm(env, number, branch="fix/%d" % number)
                self.run_guard(env, number=number)
                (at, argv), = env.calls_of("gh", "pr", "close")
                self.assertEqual(at - START, 60)
                self.assertNotIn("--delete-branch", argv)
                closed = self.entry(number)["closed"]
                self.assertEqual(closed["reason"], reason)
                self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(11)["closed"]["head"], OTHER_SHA)

    def test_owner_mode_never_merges_and_closes_at_the_window_end(self):
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT))
        self.arm(env, 7, merge_mode="owner")
        self.run_guard(env)
        self.assertEqual(env.calls_of("gh", "pr", "merge"), [])
        self.assertEqual(self.entry(7)["closed"]["reason"], "owner-window")
        env = FakeEnv()
        env.add_pr(8, checks=checks_green_at(GREEN_AT), branch="fix/y")
        env.at(8, 300, state="MERGED", merge={"oid": MERGE_SHA})
        self.arm(env, 8, merge_mode="owner", branch="fix/y")
        self.run_guard(env, number=8)
        self.assertEqual(self.entry(8)["merge"]["by"], "owner")
        self.assertEqual(env.calls_of("gh", "pr", "close"), [])

    def test_a_failed_merge_call_is_not_a_merge(self):
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT))
        env.merge_result = (1, False)
        self.arm(env, 7)
        self.run_guard(env)
        self.assertGreater(len(env.calls_of("gh", "pr", "merge")), 1)
        self.assertNotIn("merge", self.entry(7))
        self.assertEqual(self.entry(7)["closed"]["reason"], "deadline")
        env = FakeEnv()
        env.add_pr(8, checks=checks_green_at(GREEN_AT), branch="fix/y")
        env.merge_result = (124, True)
        self.arm(env, 8, branch="fix/y")
        self.run_guard(env, number=8)
        self.assertEqual(self.entry(8)["merge"]["sha"], MERGE_SHA)

    def test_a_guard_event_is_what_watch_py_wakes_on(self):
        import watch
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(None))
        self.arm(env, 7)
        self.run_guard(env)
        self.assertEqual(pr_gate.owner_key(OWNER), watch.owner_key(OWNER))
        text = "pull request closed https://github.com/o/r/pull/7 (deadline; task %s)" % self.task
        self.assertEqual(watch.pr_event(self.root, OWNER), (1, text))
        store = watch.ledger_store.open(self.root)
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual((watch.report_pr_event(store, OWNER), watch.report_pr_event(store, OWNER)), (True, False))
        self.assertEqual(out.getvalue(), "wake: %s\n" % text)
        self.assertIsNone(watch.pr_event(self.root, OWNER))

    def test_guard_runs_through_main_and_stops_when_already_recorded(self):
        env = FakeEnv()
        env.add_pr(7, checks=checks_green_at(GREEN_AT))
        self.arm(env, 7)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(pr_gate.main(["guard", self.task, "--url", "https://github.com/o/r/pull/7"], env), 0)
        calls = len(env.calls)
        code, lines = self.run_guard(env)
        self.assertEqual((code, lines[-1]["guard"], len(env.calls)), (0, "recorded", calls))


class GateScenarioTest(GateCase):
    def test_authorization_removed_after_open_blocks_the_merge(self):
        self.scenario_authorization_removed(pr_gate)

    def test_blocked_merge_state_with_green_checks_is_not_merged(self):
        self.scenario_blocked_with_green_checks(pr_gate)

    def test_a_failed_close_is_not_recorded_and_is_retried(self):
        self.scenario_close_fails_once(pr_gate)

    def test_a_push_before_create_keeps_the_reviewed_head(self):
        self.scenario_head_moves_before_create(pr_gate)

    def test_a_ledger_refusal_in_open_closes_the_new_pull_request(self):
        self.scenario_ledger_refuses_in_open(pr_gate)

    def test_a_failed_readback_in_open_closes_the_new_pull_request(self):
        self.scenario_readback_fails_in_open(pr_gate)

    def test_status_contexts_are_read_by_state(self):
        self.scenario_status_contexts(pr_gate)

    def test_owner_mode_never_merges_with_an_authorization_file(self):
        self.scenario_owner_mode_with_authorization(pr_gate)

    def test_a_pull_request_closed_outside_the_gate_is_recorded_external(self):
        self.scenario_external_close(pr_gate)


class SweepTest(GateCase):
    def test_sweep_closes_only_armed_open_overdue_pull_requests_once(self):
        self.scenario_sweep(pr_gate)

    def test_sweep_leaves_pull_requests_recorded_before_activation_and_records_a_missed_merge(self):
        env = FakeEnv(START + 1200)
        env.add_pr(7, created=START)
        env.add_pr(8, created=START, branch="fix/merged", state="MERGED", merge={"oid": MERGE_SHA})
        env.add_pr(9, created=START, branch="fix/old")
        self.arm(env, 7)
        self.arm(env, 8, branch="fix/merged")
        self.arm(env, 9, branch="fix/old")
        path = self.root / self.task / "task.json"
        task = json.loads(path.read_text())
        task["pr"][2]["added_at"] = "2026-12-01T00:00:00+00:00"
        path.write_text(json.dumps(task, indent=2) + "\n")
        (self.root / "pr-gate-activation.json").write_text(json.dumps({"activated_at": "2026-12-02T00:00:00Z"}))
        other = self.new_task(owner="other-controller")
        env.add_pr(10, created=START, branch="fix/other")
        pr_gate.ledger(["pr", other, "--owner", "other-controller", "--url", "https://github.com/o/r/pull/10",
                        "--head", SHA, "--branch", "fix/other", "--merge-mode", "owner", "--deadline-at",
                        stamp(START + 600)])
        result = pr_gate.sweep(env, OWNER)
        self.assertEqual(sorted((a["action"], a["url"][-1]) for a in result["actions"]),
                         [("closed", "7"), ("merged", "8")])
        self.assertEqual(env.prs[9]["state"], "OPEN")
        self.assertEqual(env.prs[10]["state"], "OPEN")
        self.assertEqual(self.entry(8)["merge"]["by"], "controller")
        self.assertEqual(self.events(), [])
        everyone = pr_gate.sweep(env, None)
        self.assertEqual([(a["action"], a["reason"]) for a in everyone["actions"]], [("closed", "owner-window")])
        self.assertEqual(pr_gate.sweep(env, None), {"actions": []})

    def test_sweep_leaves_an_extended_pull_request_open_until_the_cap(self):
        self.scenario_sweep_extended(pr_gate)

    def test_sweep_of_an_empty_ledger_makes_no_call(self):
        env = FakeEnv()
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(pr_gate.main(["sweep", "--owner", OWNER], env), 0)
        self.assertEqual(json.loads(out.getvalue()), {"actions": []})
        self.assertEqual(env.calls, [])


class ReportTest(GateCase):
    def test_report_exits_1_for_an_armed_pull_request_past_its_deadline(self):
        env = FakeEnv(START + 700)
        env.add_pr(7, created=START)
        self.arm(env, 7)
        listed = [{"number": 7, "url": "https://github.com/o/r/pull/7", "createdAt": stamp(START),
                   "headRefName": "fix/x", "isDraft": False},
                  {"number": 3, "url": "https://github.com/o/r/pull/3", "createdAt": stamp(START - 3600),
                   "headRefName": "dependabot/x", "isDraft": False}]
        env.open_for_branch = listed
        code, result = pr_gate.report(env, pr_gate.parser().parse_args(["report", "--repo", REPO, "--no-ci"]))
        self.assertEqual(code, 1)
        self.assertEqual([(r["number"], r["task"], r["overdue"]) for r in result["open"]],
                         [(7, self.task, True), (3, None, False)])
        env.clock = START + 300
        self.assertEqual(pr_gate.report(env, pr_gate.parser().parse_args(["report", "--repo", REPO, "--no-ci"]))[0], 0)

    def test_report_counts_an_extended_pull_request_overdue_only_past_the_cap(self):
        env = FakeEnv(START + 700)
        env.add_pr(7, created=START, checks=checks_green_at(None))
        self.arm(env, 7)
        env.open_for_branch = [{"number": 7, "url": "https://github.com/o/r/pull/7", "createdAt": stamp(START),
                                "headRefName": "fix/x", "isDraft": False}]
        args = pr_gate.parser().parse_args(["report", "--repo", REPO, "--no-ci"])
        code, result = pr_gate.report(env, args)
        self.assertEqual((code, result["open"][0]["overdue"]), (0, False))
        env.clock = START + 1500
        code, result = pr_gate.report(env, args)
        self.assertEqual((code, result["open"][0]["overdue"]), (1, True))


class RobustnessTest(GateCase):
    def test_one_refused_record_does_not_stop_the_sweep(self):
        env = FakeEnv(START + 1200)
        env.add_pr(7, created=START)
        env.add_pr(8, created=START, branch="fix/y")
        self.arm(env, 7)
        self.arm(env, 8, branch="fix/y")
        real = pr_gate.close
        calls = []

        def flaky(env, task, entry, *rest):
            calls.append(entry["number"])
            if entry["number"] == 7:
                raise ValueError("a different close is already recorded for " + entry["url"])
            return real(env, task, entry, *rest)
        with mock.patch.object(pr_gate, "close", flaky):
            result = pr_gate.sweep(env, OWNER)
        self.assertEqual([a["action"] for a in result["actions"]], ["ledger refused", "closed"])
        self.assertEqual(calls, [7, 8])
        self.assertEqual(self.entry(8)["closed"]["reason"], "deadline")

    def hold_ledger_lock(self):
        """Hold the ledger lock as another process does, past the bound of a waiter; returns what lets it go."""
        patcher = mock.patch.object(ledger_store, "LOCK_SECONDS", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)
        holder = (self.root / ".lock").open("a")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return holder.close

    def test_a_busy_ledger_lock_does_not_end_the_guard(self):
        """The guard merged or closed on GitHub and could not record it: the next poll does."""
        for number, checks, state in ((7, checks_green_at(GREEN_AT), "MERGED"), (8, no_checks, "CLOSED")):
            with self.subTest(state=state):
                env = FakeEnv()
                env.add_pr(number, checks=checks, branch="fix/%d" % number)
                self.arm(env, number, branch="fix/%d" % number)
                release, sleep = self.hold_ledger_lock(), env.sleep

                def sleep_and_release(seconds):
                    if env.prs[number]["state"] == state:
                        release()
                    sleep(seconds)
                env.sleep = sleep_and_release
                code, lines = self.run_guard(env, number=number)
                self.assertEqual(code, 0)
                self.assertEqual([line["guard"] for line in lines].count("ledger refused"), 1)
                self.assertEqual(len(env.calls_of("gh", "pr", "merge")) + len(env.calls_of("gh", "pr", "close")), 1)
                entry = self.entry(number)
                self.assertEqual(entry["merge"]["sha"] if state == "MERGED" else entry["closed"]["head"],
                                 MERGE_SHA if state == "MERGED" else SHA)

    def test_a_busy_ledger_lock_stops_one_entry_of_the_sweep_only(self):
        env = FakeEnv(START + 1200)
        env.add_pr(7, created=START)
        env.add_pr(8, created=START, branch="fix/y")
        self.arm(env, 7)
        self.arm(env, 8, branch="fix/y")
        release, run = self.hold_ledger_lock(), env.run

        def run_and_release(argv, **options):
            if argv[:4] == ["gh", "pr", "view", "8"]:
                release()
            return run(argv, **options)
        env.run = run_and_release
        first = pr_gate.sweep(env, OWNER)["actions"]
        self.assertEqual([(a["action"], a["url"].rsplit("/", 1)[1]) for a in first],
                         [("ledger refused", "7"), ("closed", "8")])
        self.assertNotIn("closed", self.entry(7))
        again = pr_gate.sweep(env, OWNER)["actions"]
        self.assertEqual([(a["action"], a["url"].rsplit("/", 1)[1]) for a in again], [("closed", "7")])
        self.assertEqual(self.entry(7)["closed"]["head"], SHA)
        self.assertEqual(pr_gate.sweep(env, OWNER), {"actions": []})

    def test_report_exits_2_when_the_required_ci_p90_exceeds_eight_and_a_half_minutes(self):
        args = pr_gate.parser().parse_args(["report", "--repo", REPO])
        env = FakeEnv()
        env.ci_walls = [420] * 18 + [600] * 2
        code, result = pr_gate.report(env, args)
        self.assertEqual((code, result["required_ci_p90_min"]), (0, 7.0))
        env.ci_walls = [420] * 17 + [530] * 3
        code, result = pr_gate.report(env, args)
        self.assertEqual((code, result["required_ci_p90_min"]), (2, 8.8))


class RemoteStoreTest(unittest.TestCase):
    def test_remote_store_armed_and_open_entries_use_service(self):
        tmp = Path(tempfile.mkdtemp(prefix="cos-prgate-remote-"))
        self.addCleanup(shutil.rmtree, tmp)
        import test_remote_store as trs
        host = trs.Host(tmp, "remote")
        tid = "0123456789abcdef"
        pr_entry = {"number": 7, "repo": "o/r", "url": "https://github.com/o/r/pull/7", "head": "cos/test",
                    "deadline_at": "2099-01-01T00:00:00+00:00",
                    "opened_at": "2026-12-20T00:00:00+00:00", "merge_mode": "controller"}
        live = {
            **trs.new_task(tid, owner="hc:default#t1"),
            "state": "running",
            "pr": [pr_entry],
            "attempts": [{"number": 1, "nonce": "a" * 16}],
        }
        stale = {**live, "pr": []}
        import item_store
        import ledger_import
        seed = tmp / "seed"
        (seed / tid).mkdir(parents=True)
        (seed / tid / "task.json").write_text(json.dumps(live), encoding="utf-8")
        service = item_store.SqliteItemStore(host.service)
        try:
            ledger_import.import_ledger(seed, service)
        finally:
            service.close()
        with host.env():
            (host.root / tid).mkdir(parents=True, exist_ok=True)
            (host.root / tid / "task.json").write_text(json.dumps(stale), encoding="utf-8")
            s = host.open()
            armed = pr_gate.armed_entries(s, remote=True, owner="hc:default#t1")
            opened = pr_gate.open_entries(s)
        self.assertEqual(len(armed), 1)
        self.assertEqual(armed[0][1]["number"], 7)
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0][1]["number"], 7)

    def test_remote_store_armed_entries_include_accepted_reported_tasks_of_the_owner(self):
        """The service's live index drops an accepted, reported task; its armed pull request still needs the sweep."""
        import item_store
        import ledger_import
        import test_remote_store as trs
        tmp = Path(tempfile.mkdtemp(prefix="cos-prgate-remote-"))
        self.addCleanup(shutil.rmtree, tmp)
        host = trs.Host(tmp, "remote")
        entry = {"repo": "o/r", "head": "cos/test", "deadline_at": "2026-12-20T00:10:00+00:00",
                 "opened_at": "2026-12-20T00:00:00+00:00", "merge_mode": "controller"}
        finished = {"state": "accepted", "report_pending": False}
        seed = tmp / "seed"
        for tid, owner, number, fields in (("0" * 15 + "1", "hc:default#t1", 7, finished),
                                           ("0" * 15 + "2", "hc:default#t1", 8, {"state": "running"}),
                                           ("0" * 15 + "3", "hc:default#t2", 9, finished)):
            task = {**trs.new_task(tid, owner=owner), **fields, "attempts": [{"number": 1, "nonce": "a" * 16}],
                    "pr": [{**entry, "number": number, "url": "https://github.com/o/r/pull/%d" % number}]}
            (seed / tid).mkdir(parents=True)
            (seed / tid / "task.json").write_text(json.dumps(task), encoding="utf-8")
        service = item_store.SqliteItemStore(host.service)
        try:
            ledger_import.import_ledger(seed, service)
        finally:
            service.close()
        with host.env():
            armed = pr_gate.armed_entries(host.open(), remote=True, owner="hc:default#t1")
        self.assertEqual(sorted(pr["number"] for _task, pr in armed), [7, 8])


# The mutations: each must make a scenario above fail (killed). A mutant that passes means the limit is no
# longer enforced by any test.
MUTATIONS = (
    ("guard deadline check removed", "late = now >= opened + DEADLINE - MARGIN", "late = False",
     "scenario_deadline"),
    ("guard cap check removed", "if now >= opened + CAP - MARGIN:", "if False:", "scenario_cap"),
    ("cap raised to 30 minutes", "CAP = 1500\n", "CAP = 1800\n", "scenario_cap"),
    ("running checks do not extend the window", "return FAILED not in states and (running or",
     "return FAILED not in states and (False or", "scenario_extended_merge"),
    ("only a running required check extends the window", "check_states(rollup, reported - {None})",
     "check_states(rollup, names)", "scenario_late_verdict"),
    ("a verdict not created yet does not extend the window", '"absent" in states and ended_lately(rollup, now)',
     "False", "scenario_verdict_not_created_yet"),
    ("sweep closes past the deadline whatever the checks say",
     'action, why = decide(pr, entry, required, now, authorized(entry))\n                if action != "close":',
     'action, why = "close", "deadline"\n                if action != "close":', "scenario_sweep_extended"),
    ("deadline raised to 15 minutes", "DEADLINE = 600\n", "DEADLINE = 900\n", "scenario_deadline"),
    ("close margin dropped", "MARGIN = 30\n", "MARGIN = 0\n", "scenario_deadline"),
    ("sweep overdue check removed", "if now < deadline - MARGIN:", "if False:", "scenario_sweep"),
    ("sweep never sees an overdue pull request", "if now < deadline - MARGIN:", "if True:", "scenario_sweep"),
    ("authorization check before merge removed", 'if not authorized:\n        return ("wait"',
     'if False:\n        return ("wait"', "scenario_authorization_removed"),
    ("mergeStateStatus check removed", 'if pr.get("mergeStateStatus") not in MERGEABLE:', "if False:",
     "scenario_blocked_with_green_checks"),
    ("pr-closed recorded without a CLOSED readback", 'if after["state"] != "CLOSED":\n        return None',
     'if False:\n        return None', "scenario_close_fails_once"),
    ("recorded head is the created head, not the reviewed --sha", '"--url", url, "--head", args.sha,',
     '"--url", url, "--head", pr["headRefOid"],', "scenario_head_moves_before_create"),
    ("unarmed pull request left open by open", 'code, _out, _err = env.run(["gh", "pr", "close", str(number),',
     'code, _out, _err = 0, "", ""; (["gh", "pr", "close", str(number),', "scenario_ledger_refuses_in_open"),
    ("unarmed pull request left open after a failed readback",
     'closed = abandon(env, repo, number, repo_dir, "it could not be read back', 'closed = False and (repo, "',
     "scenario_readback_fails_in_open"),
    ("StatusContext PENDING read as green", 'states[name] = ("green" if value == "SUCCESS" else "running"',
     'states[name] = ("green" if value in ("SUCCESS", "PENDING") else "running"', "scenario_status_contexts"),
    ("owner mode merges", 'if entry["merge_mode"] != "controller":\n        return ("wait", "owner merges")',
     'if False:\n        return ("wait", "owner merges")', "scenario_owner_mode_with_authorization"),
    ("a pull request closed outside the gate stays armed", 'elif pr["state"] == "CLOSED":\n                done = ',
     'elif False:\n                done = ', "scenario_external_close"),
    ("open creates a pull request that no check can merge", "    if not any(check.strip() for check in names):",
     "    if False:", "scenario_no_required_check"),
)


class MutationTest(GateCase):
    @classmethod
    def tearDownClass(cls):
        if MUTATION_ROWS:
            report = "\n".join("mutation | %s | %s" % row for row in MUTATION_ROWS)
            print("\n" + report, file=sys.stderr)
            target = os.environ.get("COS_PR_GATE_MUTATION_REPORT")
            if target:
                Path(target).write_text(report + "\n")

    def mutant(self, original, replacement):
        source = (SCRIPTS / "pr_gate.py").read_text()
        self.assertEqual(source.count(original), 1, original)
        directory = Path(self.tmp.name) / ("mutant-" + os.urandom(4).hex())
        directory.mkdir()
        path = directory / "pr_gate.py"
        path.write_text(source.replace(original, replacement))
        spec = importlib.util.spec_from_file_location("pr_gate_" + directory.name.replace("-", "_"), path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_original_passes_and_every_mutant_is_killed(self):
        for name, original, replacement, scenario in MUTATIONS:
            with self.subTest(mutation=name):
                self.setUp()
                getattr(self, scenario)(pr_gate)
                self.setUp()
                module = self.mutant(original, replacement)
                with self.assertRaises(AssertionError, msg="mutant survived: " + name) as killed:
                    getattr(self, scenario)(module)
                MUTATION_ROWS.append((name, "killed by %s: %s" % (scenario, str(killed.exception).splitlines()[0])))
        self.assertEqual(len(MUTATION_ROWS), len(MUTATIONS))


if __name__ == "__main__":
    unittest.main()
