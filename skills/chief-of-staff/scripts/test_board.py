"""Agent Board (board.rb): sections, checklist, escaping, read-only, gates, gh cache.

The board reads a fixture ledger built here with invented data. Every
worker- or ledger-derived field carries HOSTILE markup tagged with the field
name, so the escaping test can show each one reaches the page as text.

The HTTP tests need the webrick gem. Without it for the test Ruby, the suite
installs it into a temporary directory (`gem install --install-dir`), or uses
COS_BOARD_TEST_GEM_HOME when that names a directory that already holds it.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest


SCRIPTS = Path(__file__).resolve().parent
BOARD = SCRIPTS / "board.rb"
INBOX = SCRIPTS / "inbox.py"
RECIPE = SCRIPTS.parents[3] / "chief-of-staff-skill.rb"
RUBY = shutil.which("ruby")
NODE = shutil.which("node")
HOSTILE = "<img src=x onerror=alert(1)></script><script>alert(2)</script>&lt;\"'"
# A cwd's last path component becomes the repository name, so its marker has no slash.
REPO_MARK = "<img src=x onerror=alert(1)><script>alert(2)<script>&lt;\"'#repo"
PR_RE = re.compile(r"^https:" r"//github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/pull/[0-9]+$")
NOW = datetime.now(timezone.utc).replace(microsecond=0)


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def mark(field):
    return f"{HOSTILE}#{field}"


def at(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def task_id(n):
    return f"{n:016x}"


def fingerprint(root):
    """Every path under root with its type, mode, size, mtime and content hash."""
    result = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            info = os.lstat(path)
            digest = None
            if stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            result[str(path.relative_to(root))] = (stat.S_IFMT(info.st_mode), info.st_mode, info.st_size,
                                                   info.st_mtime_ns, digest)
        result[str(Path(dirpath).relative_to(root)) + "/"] = os.lstat(dirpath).st_mtime_ns
    return result


class Fixture:
    """An invented ledger: one task per section rule, plus hostile text."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.nonces = {}
        self.ids = {}

    def write(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")

    def task(self, n, name, state, attempts=1, kind="claude", updated=5, **extra):
        tid = task_id(n)
        self.ids[name] = tid
        directory = self.root / tid
        attempt_list = []
        for number in range(1, attempts + 1):
            nonce = secrets.token_hex(8)
            self.nonces[(tid, number)] = nonce
            attempt_list.append({"number": number, "agent": extra.pop("agent", f"worker-{name}-{number}")
                                 if number == attempts else f"old-{number}", "kind": kind,
                                 "route": "hc", "pane": None, "terminal_id": extra.pop("terminal", f"t{n}"),
                                 "created_at": at(120 - number), "nonce": nonce})
        body = {
            "id": tid, "owner": extra.pop("owner", "hc:default#t1"), "topic": extra.pop("topic", f"Topic {name}"),
            "cwd": "/tmp", "scope": "Local", "acceptance": extra.pop("acceptance", ["Criterion one", "Criterion two"]),
            "state": state, "max_attempts": 3, "attempts": attempt_list,
            "history": extra.pop("history", [{"at": at(119), "state": "queued", "note": "created"}]),
            "fresh_worker": True, "contract": "envelope-v1", "created_at": at(120),
            "last_report": extra.pop("last_report", None), "report_pending": False, "updated_at": at(updated),
        }
        body.update(extra)
        self.write(directory / "task.json", body)
        return directory

    def inbox(self, name, kind, text, minutes_ago, on=None, step=None, read=False, attempt=1):
        tid = self.ids[name]
        body = {"task_id": tid, "attempt": attempt, "nonce": self.nonces[(tid, attempt)], "kind": kind,
                "text": text, "on": on, "step": step, "at": at(minutes_ago)}
        ns = int((NOW - timedelta(minutes=minutes_ago)).timestamp() * 1e9)
        box = self.root / tid / "inbox" / ("read" if read else "")
        self.write(box / f"{attempt}-{ns}-{secrets.token_hex(8)}.json", body)

    def state(self, name, attempt=1, **fields):
        tid = self.ids[name]
        body = {"provenance": "fixture", "task_id": tid, "attempt": attempt, "status": "working",
                "updated_at": at(1), "last_event": "PostToolUse", "session_id": "fixture-session-1",
                "blocked": None, "asking": None, "error": None, "ended": None, "milestones": []}
        body.update(fields)
        self.write(self.root / tid / f"state-{attempt}.json", body)

    def checklist(self, name, items, attempt=1):
        tid = self.ids[name]
        result = subprocess.run(
            [sys.executable, str(INBOX), "tasks", "--task-dir", str(self.root / tid), "--task-id", tid,
             "--attempt", str(attempt), "--nonce", self.nonces[(tid, attempt)], "--items", json.dumps(items)],
            text=True, capture_output=True, timeout=20)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)


def build(root, hostile=True):
    """The standard fixture. Returns the Fixture."""
    h = mark if hostile else (lambda field: f"plain {field}")
    f = Fixture(root)
    gh_url = "https://github.com/example-org/demo-repo/pull/12"
    merged_url = "https://github.com/example-org/demo-repo/pull/2"
    f.task(1, "needs", "needs-user", topic=h("topic"), owner="hc:default#" + h("tag"), agent=h("agent"),
           terminal=h("terminal"),
           history=[{"at": at(110), "state": "running", "note": h("history")},
                    {"at": at(30), "state": "needs-user", "note": h("need")}],
           last_report={"at": at(25), "note": h("controller-report")},
           pr=[{"url": gh_url, "repo": "example-org/demo-repo", "number": 12, "added_at": at(40)},
               {"url": "javascript:alert(1)//github.com/x/y/pull/1", "repo": "x", "number": 1,
                "added_at": at(39)}])
    f.write(f.root / task_id(1) / "launch-prompt-1.txt", h("prompt"))
    f.state("needs", status="idle", milestones=[
        {"at": at(50), "kind": "commit", "sha": "abc1234def", "subject": h("commit")},
        {"at": at(45), "kind": "test-failed", "command": h("test-command"), "exit_code": 1},
        {"at": at(44), "kind": "pr", "url": merged_url}])
    f.inbox("needs", "step", h("step-read"), 60, step="1/3", read=True)
    f.inbox("needs", "note", h("note-unread"), 20)
    f.checklist("needs", [{"text": h("item"), "state": "doing",
                           "children": [{"text": h("child"), "state": "todo"},
                                        {"text": "Write the failing test", "state": "doing"}]},
                          {"text": "Open the draft PR", "state": "todo"}])
    f.checklist("needs", [{"text": h("item"), "state": "doing",
                           "children": [{"text": h("child"), "state": "done"},
                                        {"text": "Write the failing test", "state": "done"}]},
                          {"text": "Open the draft PR", "state": "failed"}])

    f.task(2, "blocked", "running")
    f.state("blocked", status="blocked", blocked={"tool": "Bash", "command": h("blocked"), "at": at(2)})
    f.write(f.root / task_id(2) / "digest-1.json",
            {"provenance": "fixture", "attempt": 1, "at": at(2), "did": h("did"), "now": "waiting",
             "decide": h("decide")})

    f.task(3, "asking", "running")
    f.state("asking", status="asking", updated_at=at(2), asking={"tool": None, "question": h("asking"), "at": at(2)})

    f.task(4, "waiting-owner", "running")
    f.inbox("waiting-owner", "wait", h("wait"), 3, on=f"the owner {HOSTILE}"[:80])

    f.task(5, "codex", "running", kind="codex", owner="hc:default#t10", cwd="/src/" + (REPO_MARK if hostile else "repo"),
           acceptance=[h("criterion"), "Second criterion"])
    f.inbox("codex", "question", "Which branch should I use?", 4)  # to the controller: still working

    f.task(6, "accepted-recent", "accepted", updated=60, owner="hc:default#t10",
           acceptance=["Passes A", "Passes B", "Passes C"],
           envelope={"task_id": task_id(6), "attempt": 1, "status": "done", "summary": "s", "artifacts": [],
                     "criteria": [{"criterion": "Passes A", "status": "pass", "evidence": "/x"},
                                  {"criterion": "Passes B", "status": "fail", "evidence": "/x"},
                                  {"criterion": "Passes C", "status": "unverified", "evidence": "/x"}],
                     "open_questions": []})
    f.task(7, "accepted-old", "accepted", updated=3 * 24 * 60)
    f.task(8, "cancelled", "cancelled", updated=90, owner="hc:default#t10")
    f.task(9, "queued", "queued", attempts=0, owner=None, updated=7)

    f.task(10, "bad-nonce", "running", owner=h("group"), updated=8)
    f.write(f.root / task_id(10) / "checklist-1.json",
            {"task_id": task_id(10), "attempt": 1, "nonce": "0" * 16, "at": at(5), "started_at": at(5),
             "items": [{"text": "forged item", "state": "done"}], "changes": []})

    f.task(11, "waiting-ci", "running", owner="hc:default#t10", updated=30)
    f.inbox("waiting-ci", "wait", h("wait-text"), 20, on=h("waiting-on")[:80])
    return f


def events(fixture, name, minutes, attempt=1):
    """Hook events at the given ages (minutes) in events-<n>.jsonl."""
    lines = [json.dumps({"at": at(m), "event": "PostToolUse", "status": "working", "detail": f"invented {m}"})
             for m in sorted(minutes, reverse=True)]
    fixture.write(fixture.root / fixture.ids[name] / f"events-{attempt}.jsonl", "\n".join(lines) + "\n")


LONG = ("Every pull request that the accepted plan defines is implemented on its own branch from the planned "
        "base, pushed with an explicit refspec and opened as a draft whose description has Summary and Test plan")


def demo(root):
    """The design fixture: plain invented data covering every row shape the page draws.

    Two controllers; a needs-you row, a stalled row, a waiting row, a row with a
    two-level checklist, a row with only long acceptance criteria, finished rows
    (one older than 24 h). Used by DemoTest and for screenshots.
    """
    f = Fixture(root)
    desk_a, desk_b = "hc:default#t4", "hc:default#t9"
    pr = lambda repo, n, minutes: {"url": f"https://github.com/example-org/{repo}/pull/{n}", "repo": f"example-org/{repo}",
                                   "number": n, "added_at": at(minutes)}
    f.task(1, "retry-budget", "running", owner=desk_a, cwd="/src/atlas-api", agent="cos-0000000000000001-1",
           topic="Add a retry budget to the webhook sender so one slow receiver cannot starve the others",
           pr=[pr("atlas-api", 41, 30)], updated=3)
    events(f, "retry-budget", [0.5, 2, 4, 6, 9, 14, 18, 26, 33, 41, 47, 55])
    f.checklist("retry-budget", [
        {"text": "Read the sender and its tests", "state": "done"},
        {"text": "Budget per receiver", "state": "doing",
         "children": [{"text": "Failing test for a slow receiver", "state": "done"},
                      {"text": "Token bucket in the dispatch loop", "state": "doing"},
                      {"text": "Metrics for dropped retries", "state": "todo"}]},
        {"text": "Open the draft PR and watch CI", "state": "todo"}])
    f.inbox("retry-budget", "step", "Failing test for a slow receiver committed", 40, step="1/5", read=True)
    f.inbox("retry-budget", "step", "Budget wired into the dispatch loop", 15, step="2/5", read=True)
    f.inbox("retry-budget", "step", "Token bucket written; running the integration tests", 2, step="3/5")
    f.state("retry-budget", updated_at=at(0.5), milestones=[
        {"at": at(38), "kind": "commit", "sha": "1a2b3c4d5e", "subject": "webhooks: failing test for a slow receiver"},
        {"at": at(14), "kind": "commit", "sha": "2b3c4d5e6f", "subject": "webhooks: per-receiver retry budget"},
        {"at": at(8), "kind": "test-failed", "command": "make test-integration", "exit_code": 1},
        {"at": at(3), "kind": "commit", "sha": "3c4d5e6f70", "subject": "webhooks: token bucket in the dispatch loop"}])

    f.task(2, "session-store", "running", owner=desk_a, cwd="/src/atlas-api", agent="cos-0000000000000002-1",
           topic="Migrate the session store to the v2 schema", updated=25)
    f.state("session-store", updated_at=at(25))
    events(f, "session-store", [25, 27, 31, 38, 52])
    f.checklist("session-store", [{"text": "Write the migration", "state": "done"},
                                  {"text": "Backfill in batches", "state": "doing"},
                                  {"text": "Switch reads to v2", "state": "todo"}])
    f.inbox("session-store", "step", "Backfill started for 1.2 M rows", 26, step="2/3")

    f.task(3, "macos-flake", "running", owner=desk_a, cwd="/src/setup", agent="cos-0000000000000003-2",
           topic="Fix the flaky login test on macOS runners", attempts=2, pr=[pr("setup", 88, 40)], updated=20)
    f.state("macos-flake", attempt=2, updated_at=at(20))
    events(f, "macos-flake", [20, 22, 24, 35], attempt=2)
    f.inbox("macos-flake", "wait", "CI is queued on the macOS runner; nothing else to do until it starts", 19,
            on="GitHub macOS runner", attempt=2)

    f.task(4, "audit-log", "running", owner=desk_a, cwd="/src/atlas-api", kind="codex", agent="codex-audit-log",
           topic="Write the audit log exporter", updated=4,
           acceptance=[LONG + ".",
                       "Each PR includes the plan's tests, including a mutation test for every new gate that fails "
                       "when the gate is removed, and they pass, with output saved in the task directory.",
                       "The repository gates pass on each PR's final head, with their output saved in the task "
                       "directory, and nothing is merged, applied or pushed to main by the worker."])
    f.inbox("audit-log", "note", "Exporter skeleton in place; writing the gate tests next", 4)

    finished = [(5, "rate-limit", "accepted", 50, "Rate-limit the public search endpoint", 33),
                (6, "docs-links", "accepted", 130, "Fix broken links in the operator guide", 34),
                (7, "deps", "cancelled", 200, "Bump the HTTP client to 4.x", None),
                (8, "flags", "accepted", 300, "Remove the expired feature flags", 35)]
    for n, name, state, minutes, topic, number in finished:
        f.task(n, name, state, owner=desk_a, cwd="/src/atlas-api", topic=topic, updated=minutes,
               pr=[pr("atlas-api", number, minutes + 20)] if number else [],
               acceptance=["Tests pass", "Docs updated"],
               envelope={"criteria": [{"criterion": "Tests pass", "status": "pass"},
                                      {"criterion": "Docs updated", "status": "pass"}]} if state == "accepted" else None)

    f.task(9, "export-format", "needs-user", owner=desk_b, cwd="/src/notes-app", agent="cos-0000000000000009-1",
           topic="Decide the export format for shared notebooks",
           history=[{"at": at(90), "state": "running", "note": "dispatched"},
                    {"at": at(6), "state": "needs-user",
                     "note": "Keep the v1 export format for old clients, or drop it and ship only v2?"}],
           updated=6)
    f.state("export-format", status="idle", updated_at=at(6))
    f.task(10, "release-notes", "running", owner=desk_b, cwd="/src/notes-app", agent="cos-000000000000000a-1",
           topic="Draft the release notes for 2.4", updated=1)
    f.state("release-notes", updated_at=at(1))
    events(f, "release-notes", [1, 3, 5, 8, 12])
    f.checklist("release-notes", [{"text": "Collect merged PRs since 2.3", "state": "done"},
                                  {"text": "Group by area", "state": "done"},
                                  {"text": "Write the highlights", "state": "doing"},
                                  {"text": "Owner review", "state": "todo"}])
    # Handed back to the controller: never stalled, whatever their age.
    f.task(13, "handoff-done", "running", owner=desk_b, cwd="/src/notes-app", agent="cos-000000000000000d-1",
           topic="Make sharing links expire after 30 days", pr=[pr("notes-app", 14, 50)], updated=31)
    f.state("handoff-done", updated_at=at(30))
    f.inbox("handoff-done", "step", "Expiry job and migration written", 45, step="2/3", read=True)
    f.inbox("handoff-done", "done", "PR ready for merge: https://github.com/example-org/notes-app/pull/14 (CI green)", 30)
    f.task(14, "envelope-written", "running", owner=desk_b, cwd="/src/notes-app", agent="cos-000000000000000e-1",
           topic="Audit the notebook permissions model", updated=26)
    f.state("envelope-written", updated_at=at(25))
    f.write(f.root / task_id(14) / "envelope-1.json", {"task_id": task_id(14), "attempt": 1, "status": "done"})
    f.task(15, "in-review", "reviewing", owner=desk_b, cwd="/src/notes-app", agent="cos-000000000000000f-1",
           topic="Speed up the search index rebuild", updated=40)
    f.state("in-review", updated_at=at(40))
    f.task(16, "last-step", "running", owner=desk_b, cwd="/src/notes-app", agent="cos-0000000000000010-1",
           topic="Translate the onboarding screens", updated=21)
    f.state("last-step", updated_at=at(20))
    f.inbox("last-step", "step", "All five locales reviewed; nothing left", 20, step="3/3")
    # Quiet on a middle step with no checklist: stalled, progress from the step.
    f.task(17, "quiet-step", "running", owner=desk_b, cwd="/src/notes-app", agent="cos-0000000000000011-1",
           topic="Rotate the storage credentials", updated=16)
    f.state("quiet-step", updated_at=at(15))
    f.inbox("quiet-step", "step", "Old key revoked in staging", 15, step="1/4")
    f.task(11, "sync-bug", "accepted", owner=desk_b, cwd="/src/notes-app", topic="Fix the sync conflict banner",
           updated=180, pr=[pr("notes-app", 12, 200)])
    f.task(12, "old-cleanup", "accepted", owner=desk_b, cwd="/src/notes-app", topic="Clean up the old build cache",
           updated=3 * 24 * 60)
    return f


def add_malformed(root):
    """Broken ledger files next to the good fixture; returns their task IDs."""
    root = Path(root)
    bad = {}

    def make(n, name):
        tid = task_id(0xBAD000 + n)
        (root / tid).mkdir()
        bad[name] = tid
        return root / tid

    good = json.dumps({"id": task_id(0xBAD000 + 1), "state": "running", "topic": "t", "attempts": []})
    (make(1, "truncated") / "task.json").write_text(good[: len(good) // 2])
    (make(2, "not-json") / "task.json").write_text("\x00\xff not json")
    (make(3, "array") / "task.json").write_text("[1, 2, 3]")
    os.mkfifo(make(4, "fifo") / "task.json")
    (make(5, "symlink") / "task.json").symlink_to(root / task_id(1) / "task.json")
    (make(6, "huge") / "task.json").write_text(" " * (4 * 1024 * 1024 + 10))
    (make(7, "wrong-id") / "task.json").write_text(json.dumps({"id": task_id(1), "state": "running"}))
    directory = make(8, "odd-fields")
    (directory / "task.json").write_text(json.dumps({
        "id": task_id(0xBAD000 + 8), "state": 7, "topic": ["x"], "attempts": "nope", "history": "x",
        "acceptance": {"a": 1}, "pr": "x", "last_report": [], "updated_at": "yesterday"}))
    directory = make(9, "bad-components")
    (directory / "task.json").write_text(json.dumps({
        "id": task_id(0xBAD000 + 9), "state": "running", "topic": "components",
        "attempts": [{"agent": "w", "kind": "claude", "nonce": "1" * 16, "created_at": "bad"}],
        "history": [{"at": 5}], "acceptance": ["ok"]}))
    (directory / "state-1.json").write_text("{\"attempt\": 1, \"status\": ")
    (directory / "checklist-1.json").write_text("{")
    (directory / "inbox").mkdir()
    (directory / "inbox" / "1-123-abcdef0123456789.json").write_text("garbage")
    os.mkfifo(directory / "inbox" / "1-124-abcdef0123456789.json")
    os.mkfifo(directory / "launch-prompt-1.txt")
    real = root / "elsewhere"
    real.mkdir()
    (real / "task.json").write_text(json.dumps({"id": task_id(0xBAD000 + 10), "state": "running"}))
    (root / task_id(0xBAD000 + 10)).symlink_to(real)
    bad["dir-symlink"] = task_id(0xBAD000 + 10)
    (root / "journal").mkdir()
    (root / "not-a-task").write_text("x")
    return bad


def ruby_env(extra=None):
    env = dict(os.environ)
    env.pop("COS_STATE_DIR", None)
    env.update(extra or {})
    return env


class BoardCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not RUBY:
            raise unittest.SkipTest("ruby is not on PATH")

    def setUp(self):
        # Fixture ages are relative to NOW; refresh it so a long suite does not
        # drift a row across the 10-minute stalled boundary.
        global NOW
        NOW = datetime.now(timezone.utc).replace(microsecond=0)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.fixture = build(self.state)

    def run_board(self, *args, env=None, timeout=60, ok=True):
        result = subprocess.run([RUBY, str(BOARD), *args], env=ruby_env(env), text=True,
                                capture_output=True, timeout=timeout)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def dump(self, *args, root=None, env=None):
        result = self.run_board("--dump-json", "--state-dir", str(root or self.state), *args,
                                env=env or {}, timeout=60)
        return json.loads(result.stdout)

    def rows(self, data):
        rows = data["needs_you"] + [row for group in data["groups"] for row in group["rows"]]
        return {row["id"]: row for row in rows}


class SectionTest(BoardCase):
    def test_every_owner_every_section(self):
        data = self.dump("--no-gh")
        ids = self.fixture.ids
        section = {row["id"]: row["section"] for row in self.rows(data).values()}
        self.assertEqual(len(section), 11, "every ledger task, of every owner, appears once")
        count = len(data["needs_you"]) + sum(len(g["rows"]) for g in data["groups"])
        self.assertEqual(count, 11, "no task is listed twice")
        for name in ("needs", "blocked", "asking", "waiting-owner"):
            self.assertEqual(section[ids[name]], "needs_you", name)
        for name in ("codex", "queued", "bad-nonce", "waiting-ci"):
            self.assertEqual(section[ids[name]], "working", name)
        for name in ("accepted-recent", "accepted-old", "cancelled"):
            self.assertEqual(section[ids[name]], "idle", name)
        rows = self.rows(data)
        self.assertTrue(rows[ids["accepted-recent"]]["recent"])
        self.assertFalse(rows[ids["accepted-old"]]["recent"], "idle older than 24 h is hidden by default")
        self.assertEqual(data["errors"], [])

    def test_grouped_by_controller(self):
        data = self.dump("--no-gh")
        ids = self.fixture.ids
        names = {tid: name for name, tid in ids.items()}
        self.assertEqual([names[r["id"]] for r in data["needs_you"]], ["needs", "blocked", "asking", "waiting-owner"],
                         "one Needs you list across controllers, newest first")
        tags = {names[r["id"]]: r["controller_tag"] for r in data["needs_you"]}
        self.assertEqual(tags, {"needs": mark("tag"), "blocked": "t1", "asking": "t1", "waiting-owner": "t1"})
        self.assertEqual([g["label"] for g in data["groups"]],
                         [mark("group"), "hc:default#t10", "(no controller key)", "hc:default#t1"],
                         "stable order: groups with working rows first, keyed before unkeyed, then by key")
        self.assertEqual([g["owner"] for g in data["groups"]][2], None)
        members = {g["label"]: [(names[r["id"]], r["section"]) for r in g["rows"]] for g in data["groups"]}
        self.assertEqual(members["hc:default#t10"],
                         [("codex", "working"), ("waiting-ci", "working"), ("accepted-recent", "idle"),
                          ("cancelled", "idle")],
                         "working rows first by start time, then idle rows newest first")
        self.assertEqual(members["hc:default#t1"], [("accepted-old", "idle")])
        groups = {g["label"]: g for g in data["groups"]}
        self.assertEqual(groups["hc:default#t10"]["counts"],
                         {"working": 1, "stalled": 0, "waiting": 1, "needs": 0, "idle": 2})
        self.assertEqual(groups["hc:default#t1"]["counts"]["needs"], 3, "Needs you rows count for their controller")
        self.assertEqual(groups["hc:default#t10"]["repos"], ["tmp", REPO_MARK], "repositories, most used first")
        for group in data["groups"]:
            self.assertTrue(all(r["owner"] == group["owner"] for r in group["rows"]))
            self.assertTrue(all(r["section"] != "needs_you" for r in group["rows"]))

    def test_row_fields(self):
        rows = self.rows(self.dump("--no-gh"))
        needs = rows[self.fixture.ids["needs"]]
        self.assertEqual(needs["agent"], mark("agent"))
        self.assertEqual(needs["topic"], mark("topic"))
        self.assertTrue(needs["need"].startswith(mark("need")))
        self.assertEqual([p["label"] for p in needs["prs"]], ["demo-repo#12", "demo-repo#2"],
                         "ledger PRs and state-file PR milestones; the javascript: URL is dropped")
        self.assertTrue(all(PR_RE.match(p["url"]) for p in needs["prs"]))
        self.assertTrue(needs["updated_at"])
        codex = rows[self.fixture.ids["codex"]]
        self.assertEqual(codex["kind"], "codex")
        self.assertIn({"label": "Status", "value": "no state file (Codex worker)"}, codex["facts"])
        self.assertEqual(codex["tasks"]["source"], "acceptance")
        blocked = rows[self.fixture.ids["blocked"]]
        self.assertIn(mark("blocked"), blocked["need"])
        self.assertIn(mark("decide"), blocked["need"])
        facts = {f["label"]: f for f in needs["facts"]}
        self.assertNotIn("PR", facts, "pull requests are drawn from row.prs, not a fact string")
        self.assertEqual(facts["Controller"]["value"], "hc:default#" + mark("tag"))
        self.assertIn(mark("terminal"), facts["Lane"]["value"])
        self.assertTrue(facts["Status"]["at"])

    def test_checklist_two_levels_and_timeline(self):
        rows = self.rows(self.dump("--no-gh"))
        needs = rows[self.fixture.ids["needs"]]
        tasks = needs["tasks"]
        self.assertEqual(tasks["source"], "checklist")
        self.assertEqual(tasks["items"][0]["text"], mark("item"))
        self.assertEqual([c["state"] for c in tasks["items"][0]["children"]], ["done", "done"])
        self.assertEqual(tasks["progress"], {"todo": 0, "doing": 0, "done": 2, "failed": 1, "total": 3})
        texts = [t["text"] for t in needs["timeline"]]
        self.assertIn("Write the failing test → done", texts)
        self.assertIn("Open the draft PR → failed", texts)
        self.assertIn("Plan: 3 tasks", texts)
        self.assertIn(f"From chief-of-staff {mark('prompt')}", texts)
        self.assertTrue(any(t.startswith("Commit abc1234 ") for t in texts))
        self.assertTrue(any(t.startswith("Test failed (exit 1): ") for t in texts))
        self.assertTrue(any(t.startswith("PR demo-repo#12 opened") for t in texts))
        self.assertTrue(any(t.startswith("Step 1/3 ") for t in texts), "read inbox messages count")
        self.assertTrue(any(t.startswith("Note ") for t in texts), "unread inbox messages count")
        self.assertTrue(any(t.startswith("Ledger → needs-user") for t in texts))
        stamps = [t["at"] for t in needs["timeline"]]
        self.assertEqual(stamps, sorted(stamps, reverse=True), "newest first")
        self.assertEqual(needs["last_report"]["text"], mark("note-unread"))

    def test_forged_checklist_nonce_is_not_shown(self):
        row = self.rows(self.dump("--no-gh"))[self.fixture.ids["bad-nonce"]]
        self.assertEqual(row["tasks"]["source"], "acceptance")
        self.assertEqual(row["tasks"]["note"], "checklist nonce does not match the current attempt")
        self.assertNotIn("forged item", json.dumps(row))

    def test_acceptance_marks_from_envelope(self):
        row = self.rows(self.dump("--no-gh"))[self.fixture.ids["accepted-recent"]]
        self.assertEqual([(i["text"], i["mark"]) for i in row["tasks"]["items"]],
                         [("Passes A", "pass"), ("Passes B", "fail"), ("Passes C", "unverified")])
        queued = self.rows(self.dump("--no-gh"))[self.fixture.ids["queued"]]
        self.assertEqual([i["mark"] for i in queued["tasks"]["items"]], [None, None])

    def test_question_to_controller_is_not_needs_you(self):
        row = self.rows(self.dump("--no-gh"))[self.fixture.ids["codex"]]
        self.assertEqual(row["section"], "working")


class WaitOnTest(BoardCase):
    """A needs-user task that records wait-on leaves Needs you while its dependency lives."""

    def waiter(self, dependency_state, waiting_on=None, state="needs-user"):
        root = self.base / ("wait-" + str(dependency_state))
        fixture = Fixture(root)
        on = task_id(1)
        if dependency_state:
            fixture.task(1, "dependency", dependency_state, topic="Replace the OCR host check")
        record = waiting_on or {"task": on, "since": at(9), "note": "Rerun p15-check after the fix merges",
                                "evidence": ["/tmp/decision.json"]}
        fixture.task(2, "waiter", state,
                     history=[{"at": at(10), "state": "needs-user", "note": "Owner decision: rerun after the OCR fix"},
                              {"at": at(9), "state": "needs-user", "note": "Waiting on task " + on,
                               "waiting_on": record}],
                     waiting_on=record)
        data = self.dump("--no-gh", root=root)
        return on, data, self.rows(data)[task_id(2)]

    def test_a_wait_cycle_goes_back_to_the_owner(self):
        root = self.base / "wait-cycle"
        fixture = Fixture(root)
        question = [{"at": at(10), "state": "needs-user", "note": "Owner decision recorded"}]
        fixture.task(1, "self", "needs-user", history=question, waiting_on={"task": task_id(1), "note": "self"})
        fixture.task(2, "a", "needs-user", history=question, waiting_on={"task": task_id(3), "note": "a"})
        fixture.task(3, "b", "needs-user", history=question, waiting_on={"task": task_id(2), "note": "b"})
        data = self.dump("--no-gh", root=root)
        rows = self.rows(data)
        for n in (1, 2, 3):
            self.assertEqual(rows[task_id(n)]["section"], "needs_you", n)
            self.assertIn("is a wait cycle: Owner decision recorded", rows[task_id(n)]["need"])

    def test_live_dependency_is_waiting_on_that_task(self):
        for dependency_state in ("running", "needs-user", "queued"):
            on, data, row = self.waiter(dependency_state)
            self.assertEqual(row["section"], "working", dependency_state)
            self.assertEqual(row["phase"], "waiting")
            self.assertEqual(row["waiting_on"], "task " + on)
            self.assertIsNone(row["need"])
            self.assertEqual(row["now"]["kind"], "waiting")
            self.assertEqual(row["now"]["text"], "Rerun p15-check after the fix merges (Replace the OCR host check)")
            self.assertIn({"label": "Waiting on", "value": f"task {on} ({dependency_state})"}, row["facts"])
            self.assertNotIn(task_id(2), [r["id"] for r in data["needs_you"]])

    def test_accepted_dependency_returns_the_task_to_the_controller(self):
        on, data, row = self.waiter("accepted")
        self.assertEqual(row["section"], "working")
        self.assertEqual(row["waiting_on"], "controller")
        self.assertIn(on, row["now"]["text"])
        self.assertEqual(data["needs_you"], [])

    def test_dead_or_malformed_dependency_needs_the_owner(self):
        for dependency_state in ("cancelled", None):
            on, data, row = self.waiter(dependency_state)
            expected = "cancelled" if dependency_state else "missing"
            self.assertEqual(row["section"], "needs_you", dependency_state)
            self.assertTrue(row["need"].startswith(f"dependency task {on} is {expected}: Owner decision"))
        for waiting_on in ({"task": "../escape"}, {"task": 7}, ["not", "a", "dict"]):
            _, _, row = self.waiter("running", waiting_on=waiting_on)
            self.assertEqual(row["section"], "needs_you", waiting_on)
            self.assertEqual(row["need"], "Owner decision: rerun after the OCR fix")

    def test_waiting_on_outside_needs_user_is_ignored(self):
        _, _, row = self.waiter("running", state="running")
        self.assertNotEqual(row["waiting_on"], "task " + task_id(1))
        self.assertNotIn("Waiting on", [f["label"] for f in row["facts"]])


class MalformedTest(BoardCase):
    def test_broken_files_leave_the_rest_served(self):
        bad = add_malformed(self.state)
        data = self.dump("--no-gh")
        rows = self.rows(data)
        for name, tid in self.fixture.ids.items():
            self.assertIn(tid, rows, name)
        unreadable = {e["task"]: e["reason"] for e in data["errors"]}
        for name in ("truncated", "not-json", "array", "fifo", "symlink", "huge", "wrong-id", "dir-symlink"):
            self.assertIn(bad[name], unreadable, name)
        self.assertIn("truncated or mid-rewrite", unreadable[bad["truncated"]])
        self.assertIn("exceeds 4194304 bytes", unreadable[bad["huge"]], "reads stop at the size cap")
        self.assertIn("not a regular file", unreadable[bad["fifo"]])
        # Odd field types and broken component files degrade inside the row.
        self.assertIn(bad["odd-fields"], rows)
        components = rows[bad["bad-components"]]
        self.assertEqual(components["tasks"]["source"], "acceptance")
        self.assertIn({"label": "Status", "value": "no state file"}, components["facts"])

    def test_concurrent_rewrite(self):
        target = self.state / self.fixture.ids["blocked"] / "task.json"
        original = target.read_text()
        stop = threading.Event()

        def rewrite():
            while not stop.is_set():
                with target.open("w") as handle:  # in place, not atomic: readers see partial files
                    handle.write(original[: len(original) // 3])
                    handle.flush()
                    time.sleep(0.002)
                    handle.write(original[len(original) // 3:])

        thread = threading.Thread(target=rewrite)
        thread.start()
        try:
            for _ in range(12):
                data = self.dump("--no-gh")
                rows = self.rows(data)
                for name, tid in self.fixture.ids.items():
                    if name != "blocked":
                        self.assertIn(tid, rows, name)
        finally:
            stop.set()
            thread.join()


class ReadOnlyTest(BoardCase):
    def test_dump_and_snapshot_leave_state_untouched(self):
        add_malformed(self.state)
        before = fingerprint(self.state)
        self.dump("--no-gh")
        out = self.base / "out" / "board.html"
        out.parent.mkdir()
        self.run_board("--snapshot", str(out), "--no-gh", "--state-dir", str(self.state))
        self.assertTrue(out.is_file())
        self.assertEqual(fingerprint(self.state), before)

    def test_snapshot_refuses_the_state_directory(self):
        before = fingerprint(self.state)
        for target in (self.state / "board.html", self.state / self.fixture.ids["needs"] / "b.html"):
            result = self.run_board("--snapshot", str(target), "--no-gh", "--state-dir", str(self.state),
                                    ok=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("outside the state directory", result.stderr)
        self.assertEqual(fingerprint(self.state), before)


class EscapingTest(BoardCase):
    FIELDS = ("topic", "agent", "tag", "group", "terminal", "need", "history", "controller-report", "prompt",
              "commit", "test-command", "step-read", "note-unread", "item", "child", "blocked", "decide",
              "asking", "wait", "criterion", "wait-text", "waiting-on")

    def snapshot(self):
        out = self.base / "board.html"
        self.run_board("--snapshot", str(out), "--no-gh", "--state-dir", str(self.state))
        return out, out.read_text(encoding="utf-8")

    def test_every_field_carries_the_markup_as_data(self):
        strings = []

        def collect(value):
            if isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str):
                strings.append(value)

        collect(self.dump("--no-gh"))
        for field in self.FIELDS:
            self.assertTrue(any(mark(field) in value for value in strings), field)
        self.assertIn(REPO_MARK, strings)

    def test_snapshot_html_has_no_raw_markup(self):
        _, html = self.snapshot()
        self.assertEqual(html.count("<script"), 2, "only the data block and the page script")
        self.assertEqual(html.count("</script"), 2)
        self.assertNotIn("<img", html)
        embedded = re.search(r'<script id="board-data" type="application/json">(.*?)</script>', html, re.S).group(1)
        self.assertNotIn("<", embedded)
        self.assertNotIn(">", embedded)
        data = json.loads(embedded)
        self.assertEqual(self.rows(data).keys(), self.rows(self.dump("--no-gh")).keys())

    def test_page_script_never_parses_html(self):
        source = BOARD.read_text(encoding="utf-8")
        script = source[source.index("JS = <<~'JS'"):source.index("\n  JS\n")]
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function(",
                     "setAttribute(\"on", "srcdoc", "javascript:"):
            self.assertNotIn(sink, script, sink)

    @unittest.skipUnless(NODE, "node is not on PATH")
    def test_rendered_dom_keeps_markup_as_text(self):
        out, _ = self.snapshot()
        harness = self.base / "harness.js"
        harness.write_text(DOM_HARNESS, encoding="utf-8")
        result = subprocess.run([NODE, str(harness), str(out)], text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertLessEqual(set(report["tags"]), {"DIV", "SPAN", "SECTION", "H2", "H3", "UL", "LI", "A", "P",
                                                   "TIME", "DL", "DT", "DD", "BUTTON", "B"})
        self.assertLessEqual(set(report["attributes"]),
                             {"role", "aria-expanded", "aria-hidden", "datetime", "title", "data-key"})
        self.assertIn("hc:default#" + mark("tag"), report["titles"], "the Needs you tag carries the full key as a title")
        self.assertIn(mark("tag"), report["texts"])
        self.assertIn(mark("group"), report["texts"], "the group heading shows the key as text")
        self.assertIn(", ".join(["tmp", REPO_MARK]), report["texts"], "the heading names the repositories")
        self.assertIn(REPO_MARK, report["texts"], "the detail names the repository")
        self.assertIn("waiting on " + mark("waiting-on"), report["texts"], "a waiting row says what it waits on")
        self.assertNotIn("hc:default#t1", report["initial_groups"], "an all-hidden idle group is not shown")
        self.assertIn("hc:default#t1", report["final_groups"])
        self.assertEqual(report["initial_groups"][0], mark("group"))
        self.assertEqual(report["initial_finished"], 0, "finished rows start folded")
        self.assertEqual(report["needs_none"], False)
        self.assertGreater(report["rows_before_fold"], 0)
        self.assertEqual((report["rows_after_fold"], report["fold_state"]), (0, "false"), "a band collapses")
        self.assertTrue(report["hrefs"])
        for href in report["hrefs"]:
            self.assertRegex(href, PR_RE)
        texts = "\n".join(report["texts"])
        for field in self.FIELDS:
            self.assertIn(mark(field), texts, field)
        self.assertGreater(report["expanded"], 8)


# A minimal DOM: elements only through createElement, text only through
# textContent; innerHTML throws. It runs the page script on a snapshot,
# expands every row and every "Show N more", and reports what was built.
DOM_HARNESS = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const data = html.match(/<script id="board-data" type="application\/json">([\s\S]*?)<\/script>/)[1];
const script = html.match(/<script nonce="[0-9a-f]+">([\s\S]*?)<\/script>/)[1];
const all = [];
class El {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.text = null;
    this.attributes = {}; this.listeners = {}; this.style = {}; this.className = ""; all.push(this); }
  get textContent() { return this.text !== null ? this.text : this.children.map(c => c.textContent).join(""); }
  set textContent(v) { this.children = []; this.text = String(v); }
  set innerHTML(v) { throw new Error("innerHTML used"); }
  get innerHTML() { throw new Error("innerHTML used"); }
  set outerHTML(v) { throw new Error("outerHTML used"); }
  insertAdjacentHTML() { throw new Error("insertAdjacentHTML used"); }
  appendChild(c) { if (!(c instanceof El)) throw new Error("non-element child"); this.children.push(c); return c; }
  replaceChildren(...c) { this.children = []; this.text = null; c.forEach(x => this.appendChild(x)); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  fire(t) { (this.listeners[t] || []).forEach(f => f({ key: "Enter", stopPropagation() {}, preventDefault() {} })); }
}
const ids = {};
for (const id of ["count", "status", "board", "errors"]) ids[id] = new El("div");
ids["board-data"] = { textContent: data };
const document = { createElement: t => new El(t), getElementById: id => ids[id],
  write() { throw new Error("document.write used"); } };
new Function("document", "fetch", script)(document, () => { throw new Error("snapshot fetched"); });
function walk(node, out) { out.push(node); node.children.forEach(c => walk(c, out)); return out; }
function live() { return walk(ids.board, []); }
const initial_groups = live().filter(n => n.className === "gkey").map(n => n.textContent);
const initial_finished = live().filter(n => /\bcompact\b/.test(n.className)).length;
const needs_none = live().some(n => n.className === "needs none");
const initial_texts = live().filter(n => n.text !== null).map(n => n.text);
let expanded = 0;
const seen = new Set();
for (let guard = 0; guard < 2000; guard++) {
  const more = live().find(n => n.tagName === "BUTTON" && /^Show all /.test(n.textContent));
  if (more) { more.fire("click"); continue; }
  const closed = live().find(n => n.attributes["aria-expanded"] === "false" && !/^group:/.test(n.attributes["data-key"] || ""));
  if (!closed) break;
  closed.fire("click"); expanded++;
  live().forEach(n => { if (n.text !== null) seen.add(n.text); });
}
const groupKeys = () => live().filter(n => n.className === "gkey").map(n => n.textContent);
const final_groups = groupKeys();
const nodes = live().concat(walk(ids.errors, []), [ids.count]);
// Collapse the first controller band: its rows go, its heading stays.
const bandRows = () => { const band = live().find(n => n.className === "group");
  return walk(band, []).filter(n => /^row /.test(n.className)).length; };
const rows_before_fold = bandRows();
live().find(n => /^group:/.test(n.attributes["data-key"] || "")).fire("click");
const rows_after_fold = bandRows();
const fold_state = live().find(n => /^group:/.test(n.attributes["data-key"] || "")).attributes["aria-expanded"];
const report = { tags: [...new Set(nodes.map(n => n.tagName))],
  attributes: [...new Set(nodes.flatMap(n => Object.keys(n.attributes)))],
  hrefs: nodes.filter(n => n.href !== undefined).map(n => n.href),
  texts: nodes.filter(n => n.text !== null).map(n => n.text), expanded, initial_groups, final_groups,
  initial_finished, needs_none, initial_texts, seen: [...seen], rows_before_fold, rows_after_fold, fold_state,
  detail_order: live().filter(n => n.tagName === "H3").map(n => n.textContent),
  details: live().filter(n => /^detail\b/.test(n.className)).map(d => ({
    children: d.children.map(c => c.className),
    left: walk(d.children[0], []).filter(n => n.tagName === "H3").map(n => n.textContent),
    right: walk(d.children[1], []).filter(n => n.tagName === "H3").map(n => n.textContent),
    right_texts: walk(d.children[1], []).filter(n => n.text !== null).map(n => n.text) })),
  titles: nodes.map(n => n.attributes.title).filter(Boolean) };
for (const n of nodes) for (const key of Object.keys(n))
  if (/^on/i.test(key)) throw new Error("event handler property " + key);
process.stdout.write(JSON.stringify(report));
"""


NORD = {"2E3440", "3B4252", "434C5E", "4C566A", "D8DEE9", "E5E9F0", "ECEFF4", "8FBCBB", "88C0D0", "81A1C1",
        "5E81AC", "BF616A", "D08770", "EBCB8B", "A3BE8C", "B48EAD"}
SURFACES = ("bg", "surface")
# Every foreground/background pair the page draws, from the CSS in board.rb.
# Text needs 4.5:1 (WCAG 1.4.3); state marks, the trace and the focus ring are
# non-text UI and need 3:1 (1.4.11). "Decorative" pairs carry no meaning the
# text beside them does not already give, so they get no threshold.
TEXT_PAIRS = [("text", "bg"), ("text", "surface"), ("text-2", "bg"), ("text-2", "surface"), ("link", "bg"),
              ("accent", "bg"), ("st-needs", "bg")]
UI_PAIRS = [(t, "bg") for t in ("st-working", "st-needs", "st-waiting", "st-stalled", "st-done", "st-failed",
                                 "st-queued", "st-idle", "trace-on", "accent", "link")] + \
           [(t, "surface") for t in ("st-working", "st-needs", "st-waiting", "st-stalled", "accent")]
DECORATIVE_PAIRS = [("rule", "bg"), ("rule-strong", "bg"), ("trace-off", "bg"), ("st-done", "rule"),
                    ("st-working", "rule"), ("st-failed", "rule")]


def page_css():
    source = BOARD.read_text(encoding="utf-8")
    return source[source.index("CSS = <<~'CSS'"):source.index("\n  CSS\n")]


def tokens(css=None):
    css = css or page_css()
    blocks = re.findall(r":root\{(.*?)\}", css, re.S)
    assert len(blocks) == 1, "exactly one token block"
    return dict(re.findall(r"--([a-z0-9-]+):([^;]+);", blocks[0]))


def luminance(hex_value):
    channels = [int(hex_value[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def ratio(fg, bg):
    a, b = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def contrast_report():
    """Every pair with its ratio; `python3 -c 'import test_board as t; print(t.contrast_report())'`."""
    values = tokens()
    lines = ["kind        need  ratio  foreground            background", "-" * 72]
    for kind, need, pairs in (("text", 4.5, TEXT_PAIRS), ("ui-mark", 3.0, UI_PAIRS), ("decorative", 0, DECORATIVE_PAIRS)):
        for fg, bg in pairs:
            r = ratio(values[fg], values[bg])
            verdict = "pass" if r >= need else "FAIL"
            lines.append(f"{kind:<11} {need:>4}  {r:5.2f}  --{fg:<12} {values[fg]}  --{bg:<10} {values[bg]}  "
                         f"{verdict if need else 'n/a'}")
    return "\n".join(lines)


class DesignTokenTest(unittest.TestCase):
    def test_only_nord_colors_and_only_in_the_token_block(self):
        css = page_css()
        source = BOARD.read_text(encoding="utf-8")
        page = source[source.index("def page(nonce"):source.index("# --- server")]
        root = re.search(r":root\{.*?\}", css, re.S)
        literals = list(re.finditer(r"#[0-9A-Fa-f]{3,8}\b", page))
        self.assertTrue(literals, "positive control: the token block holds hex colors")
        page_root = re.search(r":root\{.*?\}", page, re.S)
        for match in literals:
            self.assertTrue(page_root.start() <= match.start() < page_root.end(),
                            f"color literal outside the token block: {match.group()}")
            value = match.group()[1:].upper()
            self.assertIn(len(value), (6, 8), match.group())
            self.assertIn(value[:6], NORD, f"{match.group()} is not one of the 16 Nord colors")
        for function in ("rgb(", "rgba(", "hsl(", "hsla(", "hwb(", "lab(", "lch(", "oklab(", "oklch(", "color("):
            self.assertNotIn(function, page.lower(), function)
        allowed = {"solid", "none", "dark", "underline", "transparent", "inherit", "auto"}
        body = css[root.end():]
        for prop, value in re.findall(r"([a-z-]+):([^;{}]+)", body):
            if not re.search(r"(^|-)(color|background|border|outline|fill|stroke|shadow|decoration)", prop):
                continue
            if prop in ("border-radius", "border-width", "outline-offset"):
                continue
            words = re.findall(r"[A-Za-z][A-Za-z-]*", re.sub(r"var\(--[a-z0-9-]+\)|[0-9.]+(px|rem|em|%)?|!important", "", value))
            self.assertLessEqual(set(words), allowed, f"{prop}:{value}")
        self.assertEqual(tokens()["bg"], "#2E3440", "Polar Night background")

    def test_type_and_space_come_from_tokens(self):
        body = page_css()
        body = body[re.search(r":root\{.*?\}", body, re.S).end():]
        values = tokens()
        for name in ("fs-1", "fs-2", "fs-3", "fs-4", "fs-5", "s-1", "s-2", "s-3", "s-4", "s-5", "s-6", "lh", "lh-tight"):
            self.assertIn(name, values)
        for prop, value in re.findall(r"(?<![a-z-])(font-size|line-height|margin(?:-[a-z]+)?|padding(?:-[a-z]+)?|"
                                      r"gap|row-gap|column-gap):([^;{}]+)", body):
            rest = re.sub(r"var\(--[a-z0-9-]+\)|calc\(|\)|[+]|\b0\b|auto|inherit|unset", " ", value)
            self.assertEqual(rest.strip(), "", f"{prop}:{value} is not a token")
        for fg, bg in TEXT_PAIRS + UI_PAIRS + DECORATIVE_PAIRS:
            self.assertIn(fg, values)
            self.assertIn(bg, values)

    def test_contrast(self):
        values = tokens()
        for fg, bg in TEXT_PAIRS:
            self.assertGreaterEqual(ratio(values[fg], values[bg]), 4.5, (fg, bg))
        for fg, bg in UI_PAIRS:
            self.assertGreaterEqual(ratio(values[fg], values[bg]), 3.0, (fg, bg))
        css = page_css()
        css = css[re.search(r":root\{.*?\}", css, re.S).end():]
        text = {fg for fg, _ in TEXT_PAIRS}
        marks = {fg for fg, _ in UI_PAIRS + DECORATIVE_PAIRS}
        for token in re.findall(r"(?<![a-z-])color:var\(--([a-z0-9-]+)\)", css):
            self.assertIn(token, text, f"text color --{token} has no checked pair")
        for token in re.findall(r"(?:background|border(?:-[a-z]+)?|outline):[^;{}]*var\(--((?:st|trace)-[a-z]+|accent|link)\)", css):
            self.assertIn(token, marks, f"mark color --{token} has no checked pair")
        # The failed mark fails 3:1 on the surface band, so it never appears in a band.
        self.assertLess(ratio(values["st-failed"], values["surface"]), 3.0, "positive control for the rule below")
        self.assertNotIn(("st-failed", "surface"), UI_PAIRS)


class DemoTest(BoardCase):
    """The design fixture's rows: stalled, waiting, needs you, progress, groups."""

    def setUp(self):
        super().setUp()
        self.demo_root = self.base / "demo"
        self.demo = demo(self.demo_root)

    def test_row_phases_and_now(self):
        data = self.dump("--no-gh", root=self.demo_root)
        rows = self.rows(data)
        by = {name: rows[tid] for name, tid in self.demo.ids.items()}
        self.assertEqual({n: r["phase"] for n, r in by.items() if r["section"] != "idle"},
                         {"retry-budget": "working", "session-store": "stalled", "macos-flake": "waiting",
                          "audit-log": "working", "release-notes": "working", "export-format": "needs",
                          "handoff-done": "waiting", "envelope-written": "waiting", "in-review": "waiting",
                          "last-step": "waiting", "quiet-step": "stalled"})
        for name in ("handoff-done", "envelope-written", "in-review", "last-step"):
            self.assertEqual((by[name]["waiting_on"], by[name]["stalled"]), ("controller", False), name)
        self.assertEqual({n: (r["progress"]["source"], r["progress"]["done"], r["progress"]["total"])
                          for n, r in by.items() if n in ("retry-budget", "handoff-done", "quiet-step", "audit-log")},
                         {"retry-budget": ("checklist", 2, 5), "handoff-done": ("step", 2, 3),
                          "quiet-step": ("step", 1, 4), "audit-log": ("none", 0, 0)})
        self.assertTrue(by["session-store"]["stalled"])
        self.assertFalse(by["macos-flake"]["stalled"], "a waiting worker shows what it waits on, not a stalled mark")
        self.assertEqual(by["macos-flake"]["waiting_on"], "GitHub macOS runner")
        self.assertEqual(by["retry-budget"]["now"], {"kind": "doing", "text": "Token bucket in the dispatch loop"})
        self.assertEqual(by["audit-log"]["now"]["kind"], "report")
        self.assertEqual(by["audit-log"]["tasks"]["source"], "acceptance")
        self.assertEqual(by["retry-budget"]["repo"], "atlas-api")
        self.assertEqual(len(by["retry-budget"]["trace"]), 12)
        self.assertGreater(by["retry-budget"]["trace"][-1], 0, "the newest bin is on the right")
        self.assertEqual(by["session-store"]["trace"][-4:], [0, 0, 0, 0], "no activity in the last 20 minutes")
        self.assertEqual([r["id"] for r in data["needs_you"]], [self.demo.ids["export-format"]])
        groups = {g["label"]: g for g in data["groups"]}
        self.assertEqual(list(groups), ["hc:default#t4", "hc:default#t9"])
        self.assertEqual(groups["hc:default#t4"]["repos"], ["atlas-api", "setup"])
        self.assertEqual(groups["hc:default#t4"]["counts"],
                         {"working": 2, "stalled": 1, "waiting": 1, "needs": 0, "idle": 4})
        self.assertEqual(groups["hc:default#t9"]["counts"],
                         {"working": 1, "stalled": 1, "waiting": 4, "needs": 1, "idle": 2},
                         "handed-back rows count as waiting")

    def test_stalled_boundary_and_sources(self):
        root = self.base / "stall"
        f = Fixture(root)
        f.task(1, "nine", "running", updated=9)
        f.state("nine", updated_at=at(9))
        f.task(2, "eleven", "running", updated=11)
        f.state("eleven", updated_at=at(11))
        events(f, "eleven", [11, 30])
        f.task(3, "event-fresh", "running", updated=30)
        f.state("event-fresh", updated_at=at(30))
        events(f, "event-fresh", [2])
        f.task(4, "inbox-fresh", "running", updated=30)
        f.state("inbox-fresh", updated_at=at(30))
        f.inbox("inbox-fresh", "note", "still here", 3)
        f.task(5, "ledger-fresh", "running", updated=2)
        f.state("ledger-fresh", updated_at=at(30))
        f.task(6, "state-fresh", "running", updated=30)
        f.state("state-fresh", updated_at=at(1))
        f.task(7, "finished", "accepted", updated=60)
        f.task(8, "waits", "running", updated=40)
        f.inbox("waits", "wait", "queued runner", 40, on="CI")
        # Handed back to the controller, all quiet for 30 minutes.
        for n, kind in ((9, "done"), (10, "failed"), (11, "blocked")):
            f.task(n, kind, "running", updated=30)
            f.inbox(kind, "step", "earlier step", 40, step="1/3")
            f.inbox(kind, kind, f"{kind} report", 30)
        f.task(12, "step-last", "running", updated=30)
        f.inbox("step-last", "step", "last step", 30, step="3/3")
        f.task(13, "step-middle", "running", updated=30)
        f.inbox("step-middle", "step", "middle step", 30, step="2/3")
        f.task(14, "envelope", "running", updated=30)
        f.write(root / task_id(14) / "envelope-1.json", {"status": "done"})
        f.task(15, "reviewing", "reviewing", updated=30)
        f.task(16, "old-envelope", "running", attempts=2, updated=30)
        f.write(root / task_id(16) / "envelope-1.json", {"status": "failed"})  # attempt 1's, not this attempt's
        f.task(17, "done-then-note", "running", updated=30)
        f.inbox("done-then-note", "done", "done report", 35)
        f.inbox("done-then-note", "note", "one more thing", 30)  # the latest message is no longer finishing
        rows = {name: self.rows(self.dump("--no-gh", root=root))[tid] for name, tid in f.ids.items()}
        self.assertEqual({n: r["stalled"] for n, r in rows.items()},
                         {"nine": False, "eleven": True, "event-fresh": False, "inbox-fresh": False,
                          "ledger-fresh": False, "state-fresh": False, "finished": False, "waits": False,
                          "done": False, "failed": False, "blocked": False, "step-last": False,
                          "step-middle": True, "envelope": False, "reviewing": False, "old-envelope": True,
                          "done-then-note": True})
        self.assertEqual(rows["waits"]["phase"], "waiting")
        self.assertEqual(rows["waits"]["waiting_on"], "CI", "an explicit wait keeps who it waits on")
        self.assertEqual(rows["eleven"]["phase"], "stalled")
        for name in ("done", "failed", "blocked", "step-last", "envelope", "reviewing"):
            self.assertEqual((rows[name]["phase"], rows[name]["waiting_on"]), ("waiting", "controller"), name)
        self.assertEqual(rows["reviewing"]["section"], "working")

    def test_progress_without_a_checklist(self):
        root = self.base / "progress"
        f = Fixture(root)
        f.task(1, "checklist", "running")
        f.inbox("checklist", "step", "step text", 3, step="1/9")
        f.checklist("checklist", [{"text": "a", "state": "done"}, {"text": "b", "state": "todo"}])
        f.task(2, "steps", "running", acceptance=["A", "B", "C", "D", "E", "F", "G"])
        f.inbox("steps", "step", "first", 20, step="1/3", read=True)
        f.inbox("steps", "step", "second", 10, step="2/3")
        f.inbox("steps", "note", "a note after the step", 5)
        f.task(3, "neither", "running", acceptance=["A", "B", "C", "D", "E", "F", "G"])
        f.inbox("neither", "note", "no step", 3)
        f.task(4, "old-attempt-step", "running", attempts=2)
        f.inbox("old-attempt-step", "step", "attempt one", 30, step="3/4", attempt=1)
        rows = {name: self.rows(self.dump("--no-gh", root=root))[tid] for name, tid in f.ids.items()}
        progress = {n: (r["progress"]["source"], r["progress"]["done"], r["progress"]["total"]) for n, r in rows.items()}
        self.assertEqual(progress, {"checklist": ("checklist", 1, 2), "steps": ("step", 2, 3),
                                    "neither": ("none", 0, 0), "old-attempt-step": ("none", 0, 0)},
                         "acceptance criteria are never the progress denominator")
        self.assertEqual(rows["neither"]["tasks"]["source"], "acceptance", "criteria stay listed in the detail")

    @unittest.skipUnless(NODE, "node is not on PATH")
    def test_rendered_demo(self):
        out = self.base / "demo.html"
        self.run_board("--snapshot", str(out), "--no-gh", "--state-dir", str(self.demo_root))
        harness = self.base / "harness.js"
        harness.write_text(DOM_HARNESS, encoding="utf-8")
        result = subprocess.run([NODE, str(harness), str(out)], text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        texts = report["texts"]
        self.assertTrue(any(re.fullmatch(r"stalled 2[5-9] min", t) for t in texts), "the stalled word carries its age")
        self.assertIn("waiting on GitHub macOS runner", texts)
        self.assertIn("waiting on controller", texts)
        self.assertIn("no progress recorded", texts)
        self.assertIn("2/3", texts, "step-based progress")
        self.assertIn("state unknown", texts, "a PR without gh state says so")
        self.assertIn("PR ready for merge", texts, "the second line stops before the first URL")
        self.assertIn("PR ready for merge: https://github.com/example-org/notes-app/pull/14 (CI green)", texts,
                      "the detail keeps the full text")
        self.assertIn("Checklist: acceptance criteria", texts)
        starts = lambda prefix: any(t.startswith(prefix) for t in texts)
        self.assertTrue(starts("3 acceptance criteria, not yet checked by an envelope"))
        self.assertTrue(starts("2 acceptance criteria: 2 pass, 0 fail, 0 unverified"), "marks once an envelope exists")
        self.assertIn("atlas-api, setup", texts, "the band names its repositories")
        self.assertIn("Newest 6 of 11 events", report["seen"], "the timeline is collapsed past 6 and says so")
        self.assertIn("All 11 events, newest first", texts)
        self.assertEqual(report["initial_finished"], 0, "finished rows start folded")
        self.assertIn(LONG + ".", texts, "a long criterion keeps its full text")
        self.assertIn("Now", texts)
        order = report["detail_order"]
        self.assertEqual(len(order) % 5, 0)
        self.assertGreater(len(order), 5)
        for i in range(0, len(order), 5):
            self.assertIn(order[i + 1], ("Checklist", "Checklist: acceptance criteria"))
            self.assertEqual([order[i], order[i + 2], order[i + 3], order[i + 4]],
                             ["Now", "Last report", "Facts", "Timeline"], "every detail has one fixed order")
        self.assertEqual(len(report["details"]), len(order) // 5)
        for detail in report["details"]:
            self.assertEqual(detail["children"], ["dleft", "dright"], "a left and a right column, in that order")
            self.assertEqual(detail["left"][0], "Now")
            self.assertIn(detail["left"][1], ("Checklist", "Checklist: acceptance criteria"))
            self.assertEqual(detail["left"][0:1] + detail["left"][2:], ["Now", "Last report", "Facts"])
            self.assertEqual(detail["right"], ["Timeline"], "the right column holds the timeline only")


class DetailColumnsTest(BoardCase):
    """The expanded detail: two columns when wide, one in a fixed order when narrow."""

    def css(self):
        return page_css()

    def test_two_columns_from_the_wide_breakpoint(self):
        css = self.css()
        wide = re.search(r"@media \(min-width:(\d+)px\)\{(.*?)\n    \}", css, re.S)
        self.assertIsNotNone(wide, "a min-width block for the two-column detail")
        self.assertGreaterEqual(int(wide.group(1)), 761)
        self.assertLessEqual(int(wide.group(1)), 1024, "two columns at 1024px and wider")
        self.assertRegex(wide.group(2), r"\.detail\{grid-template-columns:minmax\(0,3fr\) minmax\(0,2fr\)\}")
        self.assertIn(".dleft{display:flex;flex-direction:column", wide.group(2))
        self.assertIn(".dright{display:block", wide.group(2))
        base = css[:css.index(wide.group(0))]
        self.assertRegex(base, r"\.detail\{display:grid;grid-template-columns:minmax\(0,1fr\);align-items:start")
        self.assertIn(".dleft,.dright{display:contents}", base, "narrow: the columns dissolve into one")

    def test_one_column_order_when_narrow(self):
        css = self.css()
        orders = dict(re.findall(r"\.p-([a-z]+)\{order:(\d)\}", css))
        self.assertEqual(sorted(orders, key=orders.get), ["now", "check", "report", "timeline", "facts"])
        phone = re.search(r"@media \(max-width:(\d+)px\)", css)
        self.assertLessEqual(int(phone.group(1)), 760)
        self.assertGreaterEqual(int(phone.group(1)), 600, "one column at 600px and narrower")
        self.assertLess(int(phone.group(1)), 900, "the phone rule ends before the wide rule starts")

    def test_long_text_stays_in_its_column(self):
        css = self.css()
        self.assertRegex(css, r"\.part\{[^}]*min-width:0[^}]*overflow-wrap:anywhere")
        self.assertRegex(css, r"dd\{margin:0;min-width:0\}")
        self.assertNotIn("min-width:100%", css)

    @unittest.skipUnless(NODE, "node is not on PATH")
    def test_empty_timeline_says_so_in_the_right_column(self):
        out = self.base / "board.html"
        self.run_board("--snapshot", str(out), "--no-gh", "--state-dir", str(self.state))
        html = out.read_text(encoding="utf-8")
        pattern = r'(<script id="board-data" type="application/json">)(.*?)(</script>)'
        data = json.loads(re.search(pattern, html, re.S).group(2))

        def clear(value):
            if isinstance(value, dict):
                if "timeline" in value:
                    value["timeline"] = []
                for item in value.values():
                    clear(item)
            elif isinstance(value, list):
                for item in value:
                    clear(item)

        clear(data)
        raw = json.dumps(data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        out.write_text(re.sub(pattern, lambda m: m.group(1) + raw + m.group(3), html, flags=re.S), encoding="utf-8")
        harness = self.base / "harness.js"
        harness.write_text(DOM_HARNESS, encoding="utf-8")
        result = subprocess.run([NODE, str(harness), str(out)], text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["details"])
        for detail in report["details"]:
            self.assertEqual(detail["right"], ["Timeline"])
            self.assertIn("No events recorded yet.", detail["right_texts"])


class CommandLineTest(BoardCase):
    def test_missing_webrick_is_one_line(self):
        result = subprocess.run([RUBY, "--disable-gems", str(BOARD), "--no-gh", "--port", "0",
                                 "--state-dir", str(self.state)], env=ruby_env(), text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1, result.stderr)
        self.assertIn("webrick gem is missing", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_state_dir_falls_back_to_environment(self):
        result = self.run_board("--dump-json", "--no-gh", env={"COS_STATE_DIR": str(self.state)})
        self.assertEqual(len(self.rows(json.loads(result.stdout))), 11)
        explicit = self.run_board("--dump-json", "--no-gh", "--state-dir", str(self.state),
                                  env={"COS_STATE_DIR": str(self.base / "missing")})
        self.assertEqual(len(self.rows(json.loads(explicit.stdout))), 11, "--state-dir wins")


def webrick_env():
    """Environment in which the test Ruby can load webrick, or None."""
    probe = [RUBY, "-e", "require 'webrick'"]
    if subprocess.run(probe, env=ruby_env(), capture_output=True).returncode == 0:
        return {}
    paths = subprocess.run([RUBY, "-e", "print Gem.path.join(File::PATH_SEPARATOR)"], env=ruby_env(),
                           text=True, capture_output=True).stdout
    candidates = [os.environ.get("COS_BOARD_TEST_GEM_HOME"), str(Path(tempfile.gettempdir()) / "cos-board-gems")]
    for candidate in filter(None, candidates):
        env = {"GEM_PATH": candidate + os.pathsep + paths}
        if Path(candidate).is_dir() and subprocess.run(probe, env=ruby_env(env), capture_output=True).returncode == 0:
            return env
    target = tempfile.mkdtemp(prefix="cos-board-gems-")
    install = subprocess.run([RUBY, "-S", "gem", "install", "--no-document", "--install-dir", target, "webrick"],
                             env=ruby_env(), capture_output=True, text=True, timeout=300)
    env = {"GEM_PATH": target + os.pathsep + paths}
    if install.returncode == 0 and subprocess.run(probe, env=ruby_env(env), capture_output=True).returncode == 0:
        return env
    return None


FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
case "$FAKE_GH_MODE" in
  fail) echo "gh: not logged in" >&2; exit 1 ;;
  hang) sleep 30 ;;
esac
case "$3" in
  */pull/2) printf '%s\\n' '{"isDraft":false,"state":"MERGED","mergedAt":"2026-01-01T00:00:00Z","reviewDecision":"","statusCheckRollup":[]}' ;;
  *) printf '%s\\n' '{"isDraft":true,"state":"OPEN","mergedAt":null,"reviewDecision":"REVIEW_REQUIRED","statusCheckRollup":[{"status":"IN_PROGRESS","conclusion":""},{"status":"COMPLETED","conclusion":"SUCCESS"}]}' ;;
esac
"""


class ServerBase(BoardCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.webrick = webrick_env()
        if cls.webrick is None:
            raise unittest.SkipTest("webrick is not available and could not be installed")

    def setUp(self):
        super().setUp()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.gh_log = self.base / "gh.log"

    def start(self, *args, mode="ok"):
        env = ruby_env(dict(self.webrick, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                            FAKE_GH_LOG=str(self.gh_log), FAKE_GH_MODE=mode))
        process = subprocess.Popen([RUBY, str(BOARD), "--port", "0", "--state-dir", str(self.state), *args],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def stop():
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(10)
            process.stdout.close()
            process.stderr.close()

        self.addCleanup(stop)
        self.process = process
        ready, _, _ = select.select([process.stdout], [], [], 30)
        self.assertTrue(ready, "server did not start")
        line = process.stdout.readline()
        match = re.match(r"Agent Board: http:" r"//127\.0\.0\.1:([0-9]+)/#t=([0-9a-f]{32}) ", line)
        self.assertTrue(match, line + process.stderr.read() if process.poll() is not None else line)
        self.token = match.group(2)
        return int(match.group(1))

    def request(self, port, method="GET", path="/api/board", host=None, token=True):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
            if token is True:
                connection.putheader("X-Board-Token", self.token)
            elif token is not None:
                connection.putheader("X-Board-Token", token)
            connection.endheaders()
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def gh_calls(self):
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []


class ServerTest(ServerBase):
    def test_page_and_json(self):
        port = self.start("--no-gh")
        status, headers, body = self.request(port, path="/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("<title>Agent Board</title>", body.decode())
        self.assertIn('<script id="board-data" type="application/json">null</script>', body.decode())
        status, headers, body = self.request(port)
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(len(self.rows(json.loads(body))), 11)
        self.assertEqual(self.request(port, path="/nope")[0], 404)

    def test_board_data_needs_the_run_token(self):
        port = self.start("--no-gh")
        wrong = "0" * 32 if self.token != "0" * 32 else "1" * 32
        for token in (None, "", wrong, self.token[:-1], self.token + "0", self.token.upper()):
            status, _, body = self.request(port, token=token)
            self.assertEqual(status, 403, token)
            self.assertNotIn(b"sections", body)
            self.assertNotIn(self.token.encode(), body)
        status, _, body = self.request(port)
        self.assertEqual(status, 200)
        self.assertEqual(len(self.rows(json.loads(body))), 11)
        # The page shell needs no token and holds no data, nor the token.
        status, _, page = self.request(port, path="/", token=None)
        self.assertEqual(status, 200)
        self.assertIn(b'<script id="board-data" type="application/json">null</script>', page)
        self.assertNotIn(self.token.encode(), page)
        self.assertIn(b'"X-Board-Token": token', page)
        # A second run gets a different token; the old one is refused.
        old = self.token
        second = self.start("--no-gh")
        self.assertNotEqual(self.token, old)
        self.assertEqual(self.request(second, token=old)[0], 403)
        self.process.terminate()
        self.process.wait(10)
        self.assertNotIn(self.token, self.process.stderr.read(), "the token is never logged")

    def test_poll_interval_is_at_most_ten_seconds(self):
        port = self.start("--no-gh")
        data = json.loads(self.request(port)[2])
        self.assertLessEqual(data["poll_seconds"], 10)
        page = self.request(port, path="/")[2].decode()
        poll = int(re.search(r"var POLL_MS = ([0-9]+);", page).group(1))
        self.assertLessEqual(poll, 10000)
        self.assertIn('fetch("api/board"', page)
        self.assertIn("setTimeout(poll, POLL_MS)", page)

    def test_host_header_must_be_loopback(self):
        port = self.start("--no-gh")
        for host in (f"127.0.0.1:{port}", "localhost", f"localhost:{port}", f"[::1]:{port}", "127.0.0." "2"):
            self.assertEqual(self.request(port, host=host)[0], 200, host)
        for host in ("evil.example", f"evil.example:{port}", "127.0.0.1.evil.example", "localhost.evil.example",
                     "0.0.0." "0", "[::ffff:127.0.0.1]", "", "127.0.0.1:80@evil.example", "localhost."):
            status, _, body = self.request(port, host=host)
            self.assertEqual(status, 403, host)
            self.assertNotIn(b"sections", body)
        with socket.create_connection(("127.0.0.1", port), timeout=20) as raw:
            raw.sendall(b"GET /api/board HTTP/1.0\r\n\r\n")
            reply = raw.recv(4096)
        self.assertRegex(reply[:20], rb"^HTTP/1\.[01] 403", "no Host header")

    def test_only_get_is_answered(self):
        port = self.start("--no-gh")
        before = fingerprint(self.state)
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "PROPFIND"):
            for path in ("/", "/api/board", "*"):
                status, headers, body = self.request(port, method=method, path=path)
                self.assertEqual(status, 405, (method, path))
                self.assertEqual(headers.get("Allow"), "GET")
                self.assertNotIn(b"sections", body)
        self.assertEqual(fingerprint(self.state), before)

    def test_server_never_writes_state(self):
        add_malformed(self.state)
        before = fingerprint(self.state)
        port = self.start()
        for _ in range(3):
            self.request(port)
            self.request(port, path="/")
            time.sleep(0.3)
        self.assertEqual(fingerprint(self.state), before)

    def test_gh_state_is_cached(self):
        port = self.start()
        url = "https://github.com/example-org/demo-repo/pull/12"
        first = self.rows(json.loads(self.request(port)[2]))[self.fixture.ids["needs"]]
        self.assertTrue(all(p["state"] is None for p in first["prs"]), "the first answer does not wait for gh")
        deadline = time.time() + 20
        while time.time() < deadline and len(self.gh_calls()) < 2:
            time.sleep(0.1)
        time.sleep(0.5)
        for _ in range(4):
            row = self.rows(json.loads(self.request(port)[2]))[self.fixture.ids["needs"]]
        states = {p["label"]: p["state"] for p in row["prs"]}
        self.assertEqual(states["demo-repo#12"], "draft · CI pending · review requested")
        self.assertEqual(states["demo-repo#2"], "merged")
        calls = self.gh_calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertIn(f"pr view {url} --json", calls[0] + calls[1])

    def test_gh_failure_and_no_gh_fall_back_to_links(self):
        port = self.start(mode="fail")
        self.request(port)
        deadline = time.time() + 20
        while time.time() < deadline and len(self.gh_calls()) < 2:
            time.sleep(0.1)
        time.sleep(0.5)
        row = self.rows(json.loads(self.request(port)[2]))[self.fixture.ids["needs"]]
        self.assertEqual([(p["label"], p["state"]) for p in row["prs"]], [("demo-repo#12", None), ("demo-repo#2", None)])
        self.assertTrue(all(PR_RE.match(p["url"]) for p in row["prs"]))
        self.gh_log.unlink()
        port = self.start("--no-gh")
        self.request(port)
        time.sleep(1)
        self.assertEqual(self.gh_calls(), [], "--no-gh never runs gh")

    def test_hanging_gh_never_blocks_the_page(self):
        port = self.start(mode="hang")
        for _ in range(3):
            started = time.time()
            status, _, _ = self.request(port)
            self.assertEqual(status, 200)
            self.assertLess(time.time() - started, 3)

    def test_bind_accepts_only_loopback(self):
        for bind in ("0.0.0." "0", "192.168.1." "10", "::", "example.com", "localhost", "127.0.0.1 ", "::ffff:127.0.0.1"):
            result = subprocess.run([RUBY, str(BOARD), "--bind", bind, "--port", "0", "--no-gh",
                                     "--state-dir", str(self.state)], env=ruby_env(self.webrick), text=True,
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 2, bind)
            self.assertIn("--bind must be a loopback address", result.stderr)
            self.assertNotIn("Agent Board:", result.stdout)
        port = self.start("--no-gh", "--bind", "127.0.0.1")
        self.assertEqual(self.request(port)[0], 200)


class SnapshotGhTest(ServerBase):
    """The snapshot looks PR state up synchronously, through the same cache."""

    def test_snapshot_with_gh(self):
        env = dict(self.webrick, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", FAKE_GH_LOG=str(self.gh_log))
        data = self.dump(env=env)
        row = self.rows(data)[self.fixture.ids["needs"]]
        self.assertEqual({p["label"]: p["state"] for p in row["prs"]},
                         {"demo-repo#12": "draft · CI pending · review requested", "demo-repo#2": "merged"})
        self.assertEqual(len(self.gh_calls()), 2, "one gh call per URL even though each is shown twice")


class DeployTest(unittest.TestCase):
    def test_recipe_deploys_board_and_installs_webrick(self):
        recipe = RECIPE.read_text(encoding="utf-8")
        files = re.search(r"%w\(([^)]*)\)\.each do \|file_name\|", recipe).group(1).split()
        self.assertIn("scripts/board.rb", files)
        self.assertIn("scripts/inbox.py", files)
        self.assertRegex(recipe, r"gem install[^\n]*webrick")

    @unittest.skipUnless(RUBY, "ruby is not on PATH")
    def test_webrick_install_follows_the_rbenv_node(self):
        stub = r"""
        require "json"   # the site files of ~/.config/deskstack are JSON (plan-v2 3.1)
        Res = Struct.new(:attrs) do
          def method_missing(name, *args) = (attrs[name] = args.first)
          def respond_to_missing?(*) = true
        end
        class Graph
          attr_reader :rows
          def initialize(node) = (@node = node; @rows = [])
          def node = @node
          def agents_skill_link(*) = nil
          %i[directory remote_file execute file].each do |kind|
            define_method(kind) { |name, &block| r = Res.new({}); r.instance_eval(&block); @rows << [kind, name, r.attrs] }
          end
        end
        setup = { home: "/h", user: "u", group: "g" }
        [{ setup: setup, rbenv: { root: "/h/.rbenv" } }, { setup: setup }].each do |node|
          g = Graph.new(node)
          g.instance_eval(File.read(ARGV[0]), ARGV[0])
          puts g.rows.select { |k, _, _| k == :execute }.map { |_, _, a| a[:command] }.inspect
        end
        """
        result = subprocess.run([RUBY, "-e", stub, str(RECIPE)], text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        with_rbenv, cloud = result.stdout.splitlines()
        self.assertEqual(json.loads(with_rbenv),
                         ["env RBENV_ROOT=/h/.rbenv /h/.rbenv/bin/rbenv exec gem install --no-document webrick"])
        self.assertEqual(json.loads(cloud), [], "the cloud entry has no rbenv and installs nothing")


class PlacementBoardTest(BoardCase):
    def placed(self):
        tid = self.fixture.ids['codex']
        path = self.state / tid / 'task.json'
        record = json.loads(path.read_text())
        target = dict(route='hc', session=mark('namespace')+'\x1b[31m',
                      socket_or_core=mark('core'), machine_id=None)
        record['attempts'][-1]['placement'] = dict(group_key='a'*64, generation=1,
            target=target, workspace_id=mark('space'), tab_id=mark('tab'), pane='t9')
        record['attempts'][-1]['notification_mode'] = 'inbox-only'
        path.write_text(json.dumps(record))
        registry = dict(version=1, groups={'a'*64:dict(creator_owner=record['owner'],
            target=target, generation=1, state='retained')})
        (self.state/'worker-spaces.json').write_text(json.dumps(registry))
        return tid, path, registry

    def test_safe_placement_facts_band_and_legacy(self):
        tid, path, registry = self.placed()
        before = fingerprint(self.state)
        data = self.dump('--no-gh')
        self.assertEqual(fingerprint(self.state), before)
        rows = self.rows(data)
        self.assertEqual(len(rows), 11)
        fact = next(f['value'] for f in rows[tid]['facts'] if f['label'] == 'Placement')
        for token in [mark('namespace'), mark('core'), mark('space'), mark('tab'), 'retained']:
            self.assertIn(token, fact)
        self.assertNotIn('\x1b', fact)
        self.assertIn(fact, next(g['placements'] for g in data['groups'] if rows[tid] in g['rows']))
        self.assertIn('legacy placement', rows[self.fixture.ids['queued']]['placement'])
        snapshot = self.base/'placement.html'
        self.run_board('--snapshot',str(snapshot),'--no-gh','--state-dir',str(self.state))
        html = snapshot.read_text()
        self.assertNotIn('<img src=x onerror=alert(1)>',html)
        self.assertNotIn('</script><script>alert(2)</script>',html)
        self.assertNotIn(mark('space'), html)
        self.assertNotIn(mark('namespace'), html)

    def test_stale_target_drift_and_missing_registry(self):
        tid, path, registry = self.placed()
        registry['groups']['a'*64]['target'] = dict(route='hc', session='other')
        (self.state/'worker-spaces.json').write_text(json.dumps(registry))
        self.assertIn('stale target', self.rows(self.dump('--no-gh'))[tid]['placement'])
        (self.state/'worker-spaces.json').unlink()
        self.assertIn('missing registry', self.rows(self.dump('--no-gh'))[tid]['placement'])
        record = json.loads(path.read_text())
        registry['groups']['a'*64]['target'] = record['attempts'][-1]['placement']['target']
        record['attempts'][-1]['placement_drift'] = dict(pane='t20')
        path.write_text(json.dumps(record))
        (self.state/'worker-spaces.json').write_text(json.dumps(registry))
        self.assertIn('drift', self.rows(self.dump('--no-gh'))[tid]['placement'])

    def test_invalid_registry_is_bounded_and_never_runs_native_tools(self):
        self.placed()
        target = self.state/'worker-spaces.json'
        bins = self.base/'no-native'; bins.mkdir()
        marker = self.base/'native-was-run'
        for name in ['herdr','hc','ssh','gh']:
            p=bins/name; p.write_text('#!/bin/sh\ntouch '+str(marker)+'\nexit 91\n'); p.chmod(0o700)
        env=dict(PATH=str(bins)+os.pathsep+os.environ['PATH'])
        for value in ['{', '[]', '{"version":2,"groups":{}}',
                      json.dumps(dict(version=1,groups={},padding='x'*(2*1024*1024)))]:
            target.write_text(value)
            before=fingerprint(self.state)
            data=self.dump('--no-gh',env=env)
            self.assertEqual(fingerprint(self.state),before)
            self.assertEqual(len(self.rows(data)),11)
            self.assertTrue(any(e['task']=='worker-spaces' for e in data['errors']))
        target.unlink(); target.symlink_to(self.state/self.fixture.ids['codex']/'task.json')
        self.assertTrue(self.dump('--no-gh',env=env)['errors'])
        target.unlink(); os.mkfifo(target)
        self.assertTrue(self.dump('--no-gh',env=env)['errors'])
        self.assertFalse(marker.exists())



# ---------------------------------------------------------------------------------------------------------
# The same cases against remote-inproc (ledger design 13, M7): the client config selects "reads": "remote",
# every fixture task.json is mirrored into the in-process service before board.rb runs (as the dual write
# does), and each --dump-json or --snapshot must have taken its task records from the read function
# (`ledger_client.py reads snapshot`, recorded in reads.json), not fallen back to the files.

class RemoteInproc:
    def setUp(self):
        super().setUp()
        self.services = {}

    def service_for(self, root):
        """One in-process service per ledger root a case dumps (the standard fixture, the demo roots)."""
        import test_ledger_reads
        root = Path(root).resolve()
        if root not in self.services:
            folder = self.base / ("service-%d" % len(self.services))
            folder.mkdir(mode=0o700)
            self.services[root] = test_ledger_reads.Service(folder, root)
        return self.services[root]

    def run_board(self, *args, env=None, timeout=60, ok=True):
        env = dict(env or {})
        root = args[args.index("--state-dir") + 1] if "--state-dir" in args else env.get("COS_STATE_DIR")
        if root is None or not Path(root).is_dir():   # never the real ledger; nothing to serve for a bad root
            return super().run_board(*args, env=env, timeout=timeout, ok=ok)
        service = self.service_for(root)
        service.sync()
        reads = service.client_state / "reads.json"
        if reads.exists():
            reads.unlink()
        result = super().run_board(*args, env={**env, **service.env()}, timeout=timeout, ok=ok)
        if ok and ("--dump-json" in args or "--snapshot" in args):
            read = service.reads("reads-snapshot")
            self.assertIsNotNone(read, "board.rb read nothing through the service")
            # A fixture the kernel refuses to mirror (the ownerless task, a malformed file, a FIFO) is unknown
            # to the service; board.rb reads that task alone from its file. A refused change to a task the
            # service already holds is a parked write: the service is behind, the files answer.
            if service.parked():
                self.assertEqual((read["source"], read["reason"]), ("files", "outbox"), read)
                return result
            # A file caught mid-rewrite differs from the service (diverged) and is read from the file too.
            self.assertEqual(read["source"], "remote", read)
            unknown = set(read["missing_ids"]) - set(read["diverged_ids"])
            self.assertLessEqual(unknown, service.refused, read)
            self.assertEqual(read["missing"] - read["diverged"],
                             len({name for name in service.refused
                                  if os.path.lexists(Path(root) / name / "task.json")}), read)
        return result


class RemoteInprocSectionTest(RemoteInproc, SectionTest):
    pass


class RemoteInprocWaitOnTest(RemoteInproc, WaitOnTest):
    pass


class RemoteInprocMalformedTest(RemoteInproc, MalformedTest):
    pass


class RemoteInprocReadOnlyTest(RemoteInproc, ReadOnlyTest):
    pass


class RemoteInprocEscapingTest(RemoteInproc, EscapingTest):
    pass


class RemoteInprocDemoTest(RemoteInproc, DemoTest):
    pass


class RemoteInprocDetailColumnsTest(RemoteInproc, DetailColumnsTest):
    pass


class RemoteInprocCommandLineTest(RemoteInproc, CommandLineTest):
    pass


class RemoteInprocPlacementBoardTest(RemoteInproc, PlacementBoardTest):
    pass


if __name__ == "__main__":
    unittest.main()
