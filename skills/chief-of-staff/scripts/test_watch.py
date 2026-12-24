"""Exercise watch.py run and status against private state directories and a fake hc."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


WATCH = Path(__file__).with_name("watch.py")
OWNER = "hc:space-1#t1"
OTHER = "hc:space-1#t9"
# Reads <FAKE_HC_DIR>/<terminal>.json ({"rc": n, "out": text, "sleep": s}) and
# logs each call; a terminal without a file is live and working.
FAKE_HC = """#!/usr/bin/env python3
import json, os, pathlib, sys, time
base = pathlib.Path(os.environ["FAKE_HC_DIR"])
terminal = sys.argv[-1]
with open(base / "calls.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
spec = base / (terminal.replace("/", "_") + ".json")
data = json.loads(spec.read_text()) if spec.exists() else {
    "rc": 0, "out": json.dumps({"address": terminal, "state": "live",
                                "status": {"app": "claude-code", "state": "working"}})}
time.sleep(data.get("sleep", 0))
sys.stdout.write(data["out"])
sys.exit(data["rc"])
"""
FAKE_CALLER = """import os, sys
if os.environ.get("FAKE_CALLER_FAIL"):
    sys.exit("caller probe failed")
print(os.environ["FAKE_CALLER"])
"""
LIVE = json.dumps({"address": "t5", "state": "live", "status": {"state": "working"}})
BLOCKED = json.dumps({"address": "t5", "state": "live", "status": {"state": "blocked"}})
EXITED = json.dumps({"address": "t5", "state": "exited", "status": {"state": "idle"}})
NOT_FOUND = json.dumps({"error": {"kind": "not_found", "message": "no terminal \"t5\""}})


class WatchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / "state"
        self.state.mkdir()
        self.fake = self.base / "hc"
        self.fake.mkdir()
        hc = self.base / "bin" / "hc"
        hc.parent.mkdir()
        hc.write_text(FAKE_HC)
        hc.chmod(0o755)
        caller = self.base / "caller-context.py"
        caller.write_text(FAKE_CALLER)
        self.env = dict(os.environ, COS_STATE_DIR=str(self.state), FAKE_HC_DIR=str(self.fake),
                        PATH=str(hc.parent) + os.pathsep + os.environ.get("PATH", ""),
                        COS_CALLER_CONTEXT=str(caller),
                        FAKE_CALLER=json.dumps({"verified": True, "owner": OWNER}))
        self.env.pop("FAKE_CALLER_FAIL", None)

    def task(self, task_id, state="running", route="hc", terminal="t5", owner=OWNER, number=1,
             attempts=None, indent=2, **extra):
        """A task.json in the layout tasks.py writes (json.dump, indent=2) unless indent says otherwise."""
        attempt = {"number": number, "route": route, "nonce": "0" * 16}
        if route is None:
            del attempt["route"]
        if route != "agent":
            attempt["pane"] = terminal
        attempt.update(extra)
        record = {"id": task_id, "owner": owner, "state": state, "attempts": attempts or [attempt],
                  "history": [{"state": "running"}, {"state": "starting"}]}
        (self.state / task_id).mkdir(exist_ok=True)
        (self.state / task_id / "task.json").write_text(json.dumps(record, ensure_ascii=False, indent=indent))
        return self.state / task_id

    def message(self, task_dir, name, kind, **override):
        """An inbox message as inbox.py posts it; override fields to make one the reader rejects."""
        body = {"task_id": task_dir.name, "attempt": 1, "nonce": "0" * 16, "kind": kind, "text": "x",
                "on": None, "step": None, "at": "2026-12-06T00:00:00Z"}
        body.update(override)
        (task_dir / "inbox").mkdir(exist_ok=True)
        (task_dir / "inbox" / name).write_text(json.dumps(body))

    def hc_answer(self, terminal, out, rc=0, sleep=0):
        (self.fake / (terminal + ".json")).write_text(json.dumps({"rc": rc, "out": out, "sleep": sleep}))

    def hc_calls(self):
        log = self.fake / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def run_watch(self, *extra, max_seconds="1.5"):
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(WATCH), "run", "--owner", OWNER,
                                 "--max-seconds", max_seconds, "--interval", "0.1", *extra],
                                capture_output=True, text=True, env=self.env, timeout=30)
        return result, time.monotonic() - started

    def status(self, *extra):
        result = subprocess.run([sys.executable, str(WATCH), "status", *extra],
                                capture_output=True, text=True, env=self.env, timeout=30)
        return result

    def record_file(self, owner=OWNER):
        return self.state / "watchers" / (hashlib.sha256(owner.encode()).hexdigest()[:16] + ".json")

    def assertWake(self, result, cause):
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertTrue(lines[0].startswith("wake: "), lines)
        self.assertIn(cause, lines[0])


class RunWakeTest(WatchCase):
    def test_envelope_wakes(self):
        task_dir = self.task("a" * 16, number=2)
        (task_dir / "envelope-2.json").write_text("{}")
        result, _ = self.run_watch()
        self.assertWake(result, "envelope " + "a" * 16 + " attempt 2")

    def test_waking_inbox_kinds(self):
        for index, kind in enumerate(("question", "done", "failed", "blocked", "wait")):
            with self.subTest(kind=kind):
                task_dir = self.task("%016x" % (index + 1))
                self.message(task_dir, "1-1-%08x.json" % index, kind)
                result, elapsed = self.run_watch(max_seconds="5")
                self.assertWake(result, kind + " from")
                self.assertLess(elapsed, 4)
                (task_dir / "task.json").unlink()

    def test_step_and_note_do_not_wake(self):
        task_dir = self.task("b" * 16)
        self.message(task_dir, "1-1-00000001.json", "step")
        self.message(task_dir, "1-2-00000002.json", "note")
        result, _ = self.run_watch(max_seconds="1")
        self.assertWake(result, "heartbeat")

    def test_acknowledged_message_does_not_wake(self):
        task_dir = self.task("c" * 16)
        # tasks.py inbox-ack moves a relayed message into inbox/read/.
        (task_dir / "inbox" / "read").mkdir(parents=True)
        self.message(task_dir, "read/1-1-00000001.json", "done")
        result, _ = self.run_watch(max_seconds="1")
        self.assertWake(result, "heartbeat")
        # A report that arrived before the watcher started but was never acknowledged still wakes it.
        self.message(task_dir, "1-2-00000002.json", "question")
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "question from " + "c" * 16)

    def test_ignored_or_rejected_messages_do_not_wake(self):
        task_dir = self.task("c1" * 8, attempts=[
            {"number": 1, "route": "hc", "pane": "t5", "nonce": "1" * 16, "ended_at": "2026-12-01T00:00:00+00:00"},
            {"number": 2, "route": "hc", "pane": "t5", "nonce": "0" * 16}])
        cases = {
            "done.json": {},                                           # not an inbox file name
            "x1-2-00000001.json": {},                                  # not an inbox file name
            "1-2-00000002.json": {"attempt": 1, "nonce": "1" * 16},    # an earlier attempt's message
            "2-1-00000003.json": {"attempt": 1},                       # body and name disagree
            "1-3-0000000b.json": {},                                   # name and body disagree
            "2-1-00000004.json": {"nonce": "f" * 16},                  # wrong nonce
            "2-1-00000005.json": {"task_id": "d" * 16},                # foreign task
            "2-1-00000006.json": {"extra": 1},                         # invalid fields
            "2-1-00000007.json": {"kind": "panic"},                    # invalid kind
            "2-1-00000008.json": {"text": "\u200b"},                   # empty text once cleaned
            "2-1-00000009.json": {"step": "x"},                        # invalid step
        }
        for name, override in cases.items():
            fields = dict({"attempt": 2}, **override)
            self.message(task_dir, name, fields.pop("kind", "done"), **fields)
        result, _ = self.run_watch(max_seconds="1")
        self.assertWake(result, "heartbeat")
        self.message(task_dir, "2-2-0000000a.json", "done", attempt=2)
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "done from " + "c1" * 8 + " attempt 2")

    def test_terminal_blocked_wakes(self):
        self.task("d" * 16)
        self.hc_answer("t5", BLOCKED)
        result, _ = self.run_watch()
        self.assertWake(result, "terminal t5 is blocked")

    def test_terminal_confirmed_absent_wakes(self):
        for out, rc in ((NOT_FOUND, 3), (EXITED, 0)):
            with self.subTest(rc=rc):
                (self.state / "watchers").mkdir(exist_ok=True)
                for path in (self.state / "watchers").iterdir():
                    path.unlink()
                self.task("e" * 16)
                self.hc_answer("t5", out, rc)
                result, _ = self.run_watch()
                self.assertWake(result, "terminal t5 is gone")

    def test_hc_error_does_not_wake(self):
        self.task("f" * 16)
        for out, rc in (('{"error":{"kind":"unreachable"}}', 1), ("garbage", 0), ("", 3)):
            with self.subTest(out=out, rc=rc):
                self.hc_answer("t5", out, rc)
                result, _ = self.run_watch(max_seconds="0.5")
                self.assertWake(result, "heartbeat")
        self.assertTrue(self.hc_calls())

    def test_reported_terminal_condition_does_not_wake_again(self):
        self.task("1" * 16)
        self.hc_answer("t5", BLOCKED)
        first, _ = self.run_watch()
        self.assertWake(first, "terminal t5 is blocked")
        again, _ = self.run_watch(max_seconds="0.5")
        self.assertWake(again, "heartbeat")
        # Seen healthy, the condition is forgotten; a new blocked episode wakes.
        self.hc_answer("t5", LIVE)
        healthy, _ = self.run_watch(max_seconds="0.3")
        self.assertWake(healthy, "heartbeat")
        self.hc_answer("t5", BLOCKED)
        third, _ = self.run_watch()
        self.assertWake(third, "terminal t5 is blocked")

    def test_agent_route_watches_files_only(self):
        task_dir = self.task("2" * 16, route="agent", pane="t5")
        self.hc_answer("t5", BLOCKED)
        result, _ = self.run_watch(max_seconds="0.5")
        self.assertWake(result, "heartbeat")
        self.assertEqual(self.hc_calls(), [])
        self.message(task_dir, "1-1-00000001.json", "done")
        result, _ = self.run_watch()
        self.assertWake(result, "done from")

    def test_heartbeat_at_time_limit(self):
        self.task("3" * 16)
        result, elapsed = self.run_watch(max_seconds="1")
        self.assertWake(result, "heartbeat")
        self.assertGreaterEqual(elapsed, 0.9)

    def test_latest_attempt_decides(self):
        ended = {"number": 1, "route": "hc", "pane": "t5", "nonce": "0" * 16,
                 "ended_at": "2026-12-01T00:00:00+00:00"}
        live = {"number": 2, "route": "hc", "pane": "t5", "nonce": "0" * 16}
        self.task("c2" * 8, attempts=[dict(live, number=1), dict(ended, number=2)])
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "no live attempts")
        task_dir = self.task("c3" * 8, attempts=[ended, live])
        (task_dir / "envelope-2.json").write_text("{}")
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "envelope " + "c3" * 8 + " attempt 2")

    def test_empty_watch_set_exits_at_once(self):
        self.task("4" * 16, owner=OTHER)
        self.task("5" * 16, state="needs-user")
        self.task("6" * 16, state="reviewing")
        self.task("7" * 16, ended_at="2026-12-01T00:00:00+00:00")
        result, elapsed = self.run_watch(max_seconds="20")
        self.assertWake(result, "no live attempts")
        self.assertLess(elapsed, 5)
        self.assertFalse(self.record_file().exists())


# Stands in for pr_gate.py (its sweep, and its command line as watch.py ran it earlier): logs each sweep and
# answers FAKE_SWEEP (a sweep result), or fails when that is empty.
FAKE_SWEEP = """import json, os, sys
class Env:
    pass
def sweep(env, owner):
    with open(os.environ["FAKE_SWEEP_LOG"], "a") as log:
        log.write("sweep --owner " + owner + "\\n")
    if not os.environ.get("FAKE_SWEEP"):
        raise ValueError("fake sweep failed")
    return json.loads(os.environ["FAKE_SWEEP"])
if __name__ == "__main__":
    print(json.dumps(sweep(Env(), sys.argv[3])))
"""


class PullRequestWindowTest(WatchCase):
    def setUp(self):
        super().setUp()
        gate = self.base / "fake-pr-gate.py"
        gate.write_text(FAKE_SWEEP)
        self.sweeps = self.base / "sweeps.log"
        self.env.update(COS_PR_GATE=str(gate), FAKE_SWEEP_LOG=str(self.sweeps), FAKE_SWEEP='{"actions": []}')

    def calls(self):
        return self.sweeps.read_text().splitlines() if self.sweeps.exists() else []

    def test_each_wake_runs_one_sweep_and_an_idle_sweep_prints_nothing(self):
        task_dir = self.task("c1" * 8, number=2)
        (task_dir / "envelope-2.json").write_text("{}")
        result, _ = self.run_watch()
        self.assertWake(result, "envelope " + "c1" * 8)
        self.assertEqual(self.calls(), ["sweep --owner " + OWNER])
        (task_dir / "task.json").unlink()
        result, _ = self.run_watch()
        self.assertWake(result, "no live attempts")
        self.assertEqual(len(self.calls()), 2)

    def test_sweep_actions_and_failures_follow_the_wake_line(self):
        task_dir = self.task("c2" * 8, number=2)
        (task_dir / "envelope-2.json").write_text("{}")
        self.env["FAKE_SWEEP"] = json.dumps({"actions": [
            {"action": "closed", "url": "https://github.com/o/r/pull/7", "task": "c2" * 8, "reason": "deadline"}]})
        result, _ = self.run_watch()
        self.assertEqual(result.stdout.splitlines()[1:], ["sweep: closed https://github.com/o/r/pull/7 (deadline)"])
        self.env["FAKE_SWEEP"] = ""
        result, _ = self.run_watch()
        self.assertEqual(result.stdout.splitlines()[1:], ["sweep: failed (exit 1)"])
        self.assertEqual(result.returncode, 0)

    def test_a_guard_event_wakes_once(self):
        self.task("c3" * 8)
        events = self.state / "watchers" / (hashlib.sha256(OWNER.encode()).hexdigest()[:16] + ".pr-events.jsonl")
        events.parent.mkdir(mode=0o700)
        events.write_text(json.dumps({"action": "closed", "url": "https://github.com/o/r/pull/7", "task": "c3" * 8,
                                      "reason": "red", "at": "2026-12-08T06:03:00+00:00"}) + "\n")
        result, elapsed = self.run_watch(max_seconds="5")
        self.assertWake(result, "pull request closed https://github.com/o/r/pull/7 (red; task %s)" % ("c3" * 8))
        self.assertLess(elapsed, 4)
        result, _ = self.run_watch(max_seconds="1")
        self.assertWake(result, "heartbeat")
        with events.open("a") as stream:
            stream.write(json.dumps({"action": "merged", "url": "https://github.com/o/r/pull/8", "task": "c3" * 8,
                                     "sha": "c" * 40}) + "\n")
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "pull request merged https://github.com/o/r/pull/8 (cccccccccccc; task")
        self.assertEqual(len(self.calls()), 3)


    def test_a_guard_event_whose_wake_line_was_not_written_wakes_the_next_watcher(self):
        self.task("c9" * 8)
        events = self.state / "watchers" / (hashlib.sha256(OWNER.encode()).hexdigest()[:16] + ".pr-events.jsonl")
        events.parent.mkdir(mode=0o700)
        events.write_text(json.dumps({"action": "merged", "url": "https://github.com/o/r/pull/7", "task": "c9" * 8,
                                      "sha": "c" * 40}) + "\n")
        lost = subprocess.Popen([sys.executable, str(WATCH), "run", "--owner", OWNER, "--max-seconds", "5",
                                 "--interval", "0.1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)
        lost.stdout.close()   # the reader is gone before the watcher has anything to say
        lost.stderr.read()
        lost.stderr.close()
        self.assertNotEqual(lost.wait(timeout=10), 0)
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "pull request merged https://github.com/o/r/pull/7")
        result, _ = self.run_watch(max_seconds="1")
        self.assertWake(result, "heartbeat")


class LostWakeLineTest(WatchCase):
    def test_a_blocked_terminal_whose_wake_line_was_not_written_wakes_the_next_watcher(self):
        self.task("d8" * 8)
        self.hc_answer("t5", BLOCKED)
        lost = subprocess.Popen([sys.executable, str(WATCH), "run", "--owner", OWNER, "--max-seconds", "5",
                                 "--interval", "0.1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)
        lost.stdout.close()   # the reader is gone before the watcher has anything to say
        lost.stderr.read()
        lost.stderr.close()
        self.assertNotEqual(lost.wait(timeout=10), 0)
        result, _ = self.run_watch(max_seconds="5")
        self.assertWake(result, "terminal t5 is blocked")


class RunRecordTest(WatchCase):
    def start(self):
        process = subprocess.Popen([sys.executable, str(WATCH), "run", "--owner", OWNER,
                                    "--max-seconds", "60", "--interval", "0.1"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 10
        while not self.record_file().exists():
            self.assertLess(time.monotonic(), deadline, "record never written")
            time.sleep(0.05)
        return process

    def test_record_written_then_removed_on_normal_exit(self):
        task_dir = self.task("8" * 16)
        process = self.start()
        record = json.loads(self.record_file().read_text())
        self.assertEqual(record["owner"], OWNER)
        self.assertEqual(record["pid"], process.pid)
        self.assertEqual(record["tasks"], [{"task": "8" * 16, "attempt": 1, "route": "hc"}])
        started = datetime.fromisoformat(record["started_at"])
        self.assertAlmostEqual((datetime.fromisoformat(record["expires_at"]) - started).total_seconds(), 60, delta=1)
        self.assertEqual(self.status("--owner", OWNER).stdout and
                         json.loads(self.status("--owner", OWNER).stdout)["armed"], True)
        (task_dir / "envelope-1.json").write_text("{}")
        out, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        self.assertIn("wake: envelope", out)
        self.assertFalse(self.record_file().exists())

    def test_record_tasks_follow_the_live_set(self):
        self.task("c4" * 8)
        process = self.start()
        self.task("c5" * 8, route="agent")
        expected = [{"task": "c4" * 8, "attempt": 1, "route": "hc"},
                    {"task": "c5" * 8, "attempt": 1, "route": "agent"}]
        deadline = time.monotonic() + 10
        while json.loads(self.record_file().read_text())["tasks"] != expected:
            self.assertLess(time.monotonic(), deadline, self.record_file().read_text())
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=10)

    def test_exiting_watcher_keeps_a_newer_watchers_record(self):
        self.task("c6" * 8)
        first = self.start()
        second = subprocess.Popen([sys.executable, str(WATCH), "run", "--owner", OWNER,
                                   "--max-seconds", "60", "--interval", "0.1"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        self.addCleanup(lambda: second.poll() is None and second.kill())
        deadline = time.monotonic() + 10
        while json.loads(self.record_file().read_text())["pid"] != second.pid:
            self.assertLess(time.monotonic(), deadline, "second watcher never wrote its record")
            time.sleep(0.05)
        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=10)
        self.assertEqual(json.loads(self.record_file().read_text())["pid"], second.pid)
        self.assertTrue(json.loads(self.status("--owner", OWNER).stdout)["armed"])
        second.send_signal(signal.SIGTERM)
        second.communicate(timeout=10)
        self.assertFalse(self.record_file().exists())

    def test_a_newer_watcher_ends_the_older_one_so_one_wake_is_reported(self):
        task_dir = self.task("c7" * 8)
        first = self.start()
        second = subprocess.Popen([sys.executable, str(WATCH), "run", "--owner", OWNER,
                                   "--max-seconds", "60", "--interval", "0.1"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        self.addCleanup(lambda: second.poll() is None and second.kill())
        out, err = first.communicate(timeout=10)   # ends by itself: nothing woke it and nobody stopped it
        self.assertEqual((first.returncode, err), (0, ""))
        self.assertEqual(out, "superseded: watcher %d now watches for %s\n" % (second.pid, OWNER))
        self.assertTrue(json.loads(self.status("--owner", OWNER).stdout)["armed"])
        (task_dir / "envelope-1.json").write_text("{}")
        out, _ = second.communicate(timeout=10)
        self.assertIn("wake: envelope", out)

    def test_a_watcher_that_starts_during_a_ledger_read_keeps_its_record(self):
        """The older watcher looks for a successor, then reads the ledger; the newer one writes its record meanwhile."""
        self.task("ca" * 8)
        newer = subprocess.Popen(["sleep", "60"])
        self.addCleanup(newer.wait)
        self.addCleanup(newer.kill)
        program = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import watch
record, newer, reads, real = Path(sys.argv[2]), int(sys.argv[3]), [], watch.watched_attempts
def read(store, owner):
    items = real(store, owner)
    reads.append(1)
    if len(reads) == 2:   # the live set has changed, so the older watcher is about to write its record again
        record.write_text(json.dumps(dict(json.loads(record.read_text()), pid=newer)))
        items = items + [dict(items[0], task="cb" * 8)]
    return items
watch.watched_attempts = read
sys.exit(watch.main(["run", "--owner", sys.argv[4], "--max-seconds", "5", "--interval", "0.1"]))
"""
        result = subprocess.run([sys.executable, "-c", program, str(WATCH.parent), str(self.record_file()),
                                 str(newer.pid), OWNER], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, "superseded: watcher %d now watches for %s\n" % (newer.pid, OWNER), ""))
        self.assertEqual(json.loads(self.record_file().read_text())["pid"], newer.pid)

    def test_a_record_of_a_dead_watcher_ends_nobody(self):
        self.task("c8" * 8)
        first = self.start()
        gone = subprocess.Popen(["true"])
        gone.wait()
        record = json.loads(self.record_file().read_text())
        self.record_file().write_text(json.dumps(dict(record, pid=gone.pid)))
        with self.assertRaises(subprocess.TimeoutExpired):
            first.communicate(timeout=2.5)
        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=10)

    def test_record_removed_on_sigterm(self):
        self.task("9" * 16)
        process = self.start()
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=10)
        self.assertNotEqual(process.returncode, 0)
        self.assertFalse(self.record_file().exists())
        self.assertEqual(json.loads(self.status("--owner", OWNER).stdout)["armed"], False)


class StatusTest(WatchCase):
    def write_record(self, pid, expires_in):
        now = datetime.now(timezone.utc)
        self.record_file().parent.mkdir(exist_ok=True)
        self.record_file().write_text(json.dumps({
            "owner": OWNER, "pid": pid, "started_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=expires_in)).isoformat(), "tasks": []}))

    def sleeper(self):
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (process.kill(), process.wait()))
        return process.pid

    def dead_pid(self):
        process = subprocess.Popen(["true"])
        process.wait()
        return process.pid

    def read(self, *extra):
        result = self.status(*extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_unarmed(self):
        self.task("a1" * 8)
        data = self.read("--owner", OWNER)
        expected = [{"task": "a1" * 8, "attempt": 1, "route": "hc"}]
        self.assertEqual(data, {"owner": OWNER, "live": expected, "unguarded": expected, "armed": False,
                                "retirement": None})

    def test_armed(self):
        self.task("a2" * 8)
        self.write_record(self.sleeper(), 600)
        data = self.read("--owner", OWNER)
        self.assertTrue(data["armed"])
        self.assertEqual(len(data["unguarded"]), 1)

    def test_agent_only_is_not_unguarded(self):
        self.task("a3" * 8, route="agent")
        data = self.read("--owner", OWNER)
        self.assertEqual(data["live"], [{"task": "a3" * 8, "attempt": 1, "route": "agent"}])
        self.assertEqual(data["unguarded"], [])

    def test_attempt_without_route_is_not_agent(self):
        self.task("c7" * 8, route=None)
        data = self.read("--owner", OWNER)
        self.assertEqual(data["unguarded"], [{"task": "c7" * 8, "attempt": 1, "route": "herdr"}])

    def test_latest_attempt_decides(self):
        ended = {"number": 1, "route": "hc", "pane": "t5", "ended_at": "2026-12-01T00:00:00+00:00"}
        live = {"number": 2, "route": "hc", "pane": "t5"}
        self.task("c8" * 8, attempts=[ended, live])
        self.task("c9" * 8, attempts=[dict(live, number=1), dict(ended, number=2)])
        self.assertEqual(self.read("--owner", OWNER)["unguarded"],
                         [{"task": "c8" * 8, "attempt": 2, "route": "hc"}])

    def test_needs_user_and_reviewing_are_not_unguarded(self):
        self.task("a4" * 8, state="needs-user", worker_settled=False)
        self.task("a5" * 8, state="reviewing")
        self.task("a6" * 8, state="starting", route="herdr1", terminal="w1:p2")
        self.task("a7" * 8, ended_at="2026-12-01T00:00:00+00:00")
        data = self.read("--owner", OWNER)
        self.assertEqual(data["unguarded"], [{"task": "a6" * 8, "attempt": 1, "route": "herdr1"}])

    def test_expired_record_is_not_armed(self):
        self.task("a8" * 8)
        self.write_record(self.sleeper(), -5)
        self.assertFalse(self.read("--owner", OWNER)["armed"])

    def test_pid_one_or_zero_is_not_armed(self):
        self.task("d1" * 8)
        for pid in (1, 0):
            with self.subTest(pid=pid):
                self.write_record(pid, 600)
                self.assertFalse(self.read("--owner", OWNER)["armed"])

    def test_dead_pid_is_not_armed(self):
        self.task("a9" * 8)
        self.write_record(self.dead_pid(), 600)
        self.assertFalse(self.read("--owner", OWNER)["armed"])

    def test_other_owner_record_does_not_arm(self):
        self.task("b1" * 8)
        self.write_record(self.sleeper(), 600)
        data = self.read("--owner", OTHER)
        self.assertEqual((data["live"], data["armed"]), ([], False))

    def test_owner_resolved_by_caller_context(self):
        self.task("b2" * 8)
        data = self.read()
        self.assertEqual(data["owner"], OWNER)
        self.assertEqual(len(data["unguarded"]), 1)
        self.env["FAKE_CALLER"] = json.dumps({"verified": True, "socket": "/s", "pane_id": "w1:p1"})
        self.assertEqual(self.read()["owner"], "/s#w1:p1")
        self.env["FAKE_CALLER_FAIL"] = "1"
        failed = self.status()
        self.assertEqual((failed.returncode, failed.stdout), (1, ""))

    def test_nothing_to_guard_skips_owner_resolution(self):
        self.env["FAKE_CALLER_FAIL"] = "1"
        self.assertEqual(self.read(), {"owner": None, "live": None, "unguarded": [], "armed": None})
        self.task("d2" * 8, route="agent")
        self.task("d3" * 8, state="needs-user")
        self.task("d4" * 8, ended_at="2026-12-01T00:00:00+00:00")
        self.assertEqual(self.read(), {"owner": None, "live": None, "unguarded": [], "armed": None})
        # Any owner's live non-agent attempt makes status resolve the owner (failing here).
        self.task("d5" * 8, owner=OTHER)
        failed = self.status()
        self.assertEqual((failed.returncode, failed.stdout), (1, ""))
        del self.env["FAKE_CALLER_FAIL"]
        self.assertEqual(self.read(), {"owner": OWNER, "live": [{"task": "d2" * 8, "attempt": 1, "route": "agent"}],
                                       "unguarded": [], "armed": False, "retirement": None})

    def test_byte_prefilter_matches_full_parse(self):
        """The raw-bytes shortcut never hides a live task, whatever the file's layout."""
        expected = []
        for index, (indent, state) in enumerate(((2, "running"), (2, "starting"), (None, "running"),
                                                 (4, "running"), (1, "running"), (2, "done"),
                                                 (None, "done"), (2, "needs-user"))):
            task_id = "e%d" % index * 8
            self.task(task_id, state=state, indent=indent)
            if state in ("running", "starting"):
                expected.append({"task": task_id, "attempt": 1, "route": "hc"})
        # An escaped state value, which only a parse reads as running.
        path = self.task("f0" * 8, state="running") / "task.json"
        path.write_text(path.read_text().replace('"state": "running"', '"state": "\\u0072unning"', 1))
        expected.append({"task": "f0" * 8, "attempt": 1, "route": "hc"})
        # A nested object whose keys land on two-space lines in an indent=1 file.
        record = {"id": "f1" * 8, "owner": OWNER, "meta": {"state": "done"}, "state": "running",
                  "attempts": [{"number": 1, "route": "hc", "pane": "t5"}]}
        (self.state / ("f1" * 8)).mkdir()
        (self.state / ("f1" * 8) / "task.json").write_text(json.dumps(record, indent=1))
        expected.append({"task": "f1" * 8, "attempt": 1, "route": "hc"})
        expected.sort(key=lambda item: item["task"])
        self.assertEqual(self.read("--owner", OWNER)["unguarded"], expected)

    def test_status_writes_nothing(self):
        self.task("b3" * 8)
        before = sorted(p.relative_to(self.state) for p in self.state.rglob("*"))
        self.read("--owner", OWNER)
        self.assertEqual(sorted(p.relative_to(self.state) for p in self.state.rglob("*")), before)


# A fast stand-in for hc: pre-rendered answers, one `cat` per call (FAKE_HC_FAIL breaks one verb);
# `hc connect` serves the read-only document RPC from the same directory (test_retirable.World.export).
SH_HC = """#!/bin/sh
d=$FAKE_HC_WORLD_DIR
case "$FAKE_HC_FAIL" in ?*) case "$*" in *"$FAKE_HC_FAIL"*) echo '{"error":{"kind":"transport"}}' >&2; exit 2;; esac;; esac
case "$1 $2" in
  "server status") exec cat "$d/server.json" ;;
  "ls --all") exec cat "$d/ls.json" ;;
  "get --json") [ -f "$d/get-$3.json" ] && exec cat "$d/get-$3.json"; echo '{"error":{"kind":"not_found"}}' >&2; exit 3 ;;
  "connect --session") exec python3 -I -S "$d/connect.py" "$d" ;;
esac
exit 64
"""


class RetirementStatusTest(unittest.TestCase):
    """T31-T33: `status` reports what tasks.py retirable lists (plan 87a217115737471b)."""

    def setUp(self):
        import test_retirable
        self.fixture = test_retirable
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.world = world = test_retirable.World(self.base)
        for address in ("t3j", "t4t", "t4x"):
            world.controller(address)
        world.controller("t45", state="finished")
        self.T4T = test_retirable.T4T
        self.ids = dict(
            due=world.worker("t60", "accepted", self.T4T),
            reviewing=world.worker("t61", "reviewing", self.T4T),
            finished=world.worker("t50", "cancelled", self.T4T, hc_state="finished", status=None),
            blocked=world.worker("t54", "running", self.T4T, task_change={"envelope_receipt": None}),
            orphan=world.worker("t4r", "accepted", test_retirable.T45, root=world.v2),
            working=world.worker("t6k", "accepted", self.T4T, status="working"))
        world.outside("t56", "t4t")
        world.outside("t57", "t4t", outcome="accepted", name="cos-cosfix-1208")
        world.anchor("t4y", "t4t")
        self.running = world.v1 / ("a1" * 8)
        self.running.mkdir()
        (self.running / "task.json").write_text(json.dumps({
            "id": "a1" * 8, "owner": self.T4T, "state": "running",
            "attempts": [{"number": 1, "route": "hc", "pane": "t70"}]}, indent=2))
        self.render()
        hc = self.base / "bin" / "hc"
        hc.parent.mkdir()
        hc.write_text(SH_HC)
        hc.chmod(0o755)
        self.env = dict(os.environ, HOME=str(world.home), COS_STATE_DIR=str(world.v1),
                        FAKE_HC_WORLD_DIR=str(self.base / "hc-world"), PYTHONDONTWRITEBYTECODE="1",
                        PATH=str(hc.parent) + os.pathsep + os.environ.get("PATH", ""))
        for key in ("HC_SOCKET", "FAKE_HC_FAIL"):
            self.env.pop(key, None)

    def render(self):
        self.world.export(self.base / "hc-world")

    def status(self, *extra, ok=True):
        result = subprocess.run([sys.executable, str(WATCH), "status", "--owner", self.T4T, *extra],
                                capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_t31_status_reports_the_retirement_summary(self):
        data = self.status()
        self.assertEqual(sorted(item["task"] for item in data["unguarded"]), sorted(["a1" * 8, self.ids["blocked"]]))
        summary = data["retirement"]
        self.assertEqual({key: summary[key] for key in ("due", "finished", "outside", "outside_open", "orphan",
                                                         "blocked")},
                         {"due": ["t60", "t61"], "finished": ["t50"], "outside": ["t57"], "outside_open": ["t56"],
                          "orphan": ["t4r"], "blocked": ["t54"]})
        retire = {row["address"]: row for row in summary["retire"]}
        self.assertEqual(sorted(retire), ["t50", "t57", "t60", "t61"])
        self.assertEqual((retire["t60"]["class"], retire["t60"]["task_state"], retire["t60"]["task_id"]),
                         ("retire-now", "accepted", self.ids["due"]))
        self.assertEqual(retire["t61"]["task_state"], "reviewing")
        self.assertEqual(retire["t60"]["command"], self.fixture.retire_command(self.ids["due"], self.T4T, "t60"))
        self.assertIn("--outside", retire["t57"]["command"])
        only = self.status("--retirement-only")
        self.assertEqual(only, {"owner": self.T4T, "retirement": summary})

    def test_t31_non_hc_owner_has_no_retirement(self):
        result = subprocess.run([sys.executable, str(WATCH), "status", "--owner", "/s#w1:p1", "--retirement-only"],
                                capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(json.loads(result.stdout), {"owner": "/s#w1:p1", "retirement": None})

    def test_t32_hc_error_gives_null_and_the_rest_unchanged(self):
        healthy = self.status()
        for failing in ("ls", "server", "get"):
            with self.subTest(failing=failing):
                self.env["FAKE_HC_FAIL"] = failing
                broken = self.status()
                self.assertIsNone(broken.pop("retirement"))
                self.assertEqual(broken, {key: value for key, value in healthy.items() if key != "retirement"})
                self.assertEqual(self.status("--retirement-only"), {"owner": self.T4T, "retirement": None})

    def test_t33_status_with_retirement_writes_nothing(self):
        def tree():
            return sorted((str(p.relative_to(self.base)), p.stat().st_mtime_ns) for p in self.base.rglob("*"))
        before = tree()
        self.status()
        self.status("--retirement-only")
        self.assertEqual(tree(), before)

    def test_t31_retirement_part_adds_under_half_a_second(self):
        """1,100 task directories and 30 terminals, most of them workers ready to retire: the retirement part,
        prune check included (hc reads, one document read, one owner scan of the root), stays under 0.5 s."""
        world = self.world
        for index in range(1100 - len(list(world.v1.iterdir()))):
            task_dir = world.v1 / ("%016x" % (0xb000000000000000 + index))
            task_dir.mkdir()
            (task_dir / "task.json").write_text(json.dumps({"id": task_dir.name, "owner": self.T4T,
                                                            "state": "accepted", "attempts": []}, indent=2))
        added = 30 - sum(1 for t in world.hc.terminals.values() if (t.get("name") or "").startswith("cos-"))
        for index in range(added):
            world.worker("t8%s" % format(index, "x"), "accepted", self.T4T)
        self.render()
        # Wall time on a host running ~6x more processes than cores measures the scheduler, so the
        # added work is measured as CPU time (this process and its hc children); wall time is held
        # to the same bound whenever the host is not oversubscribed (load average <= cores).
        probe = ("import json, resource, sys, time\nsys.path.insert(0, sys.argv[1])\n"
                 "def cpu():\n    own, kids = (resource.getrusage(who) for who in "
                 "(resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))\n"
                 "    return own.ru_utime + own.ru_stime + kids.ru_utime + kids.ru_stime\n"
                 "import watch\nstarted, used = time.monotonic(), cpu()\nsummary = watch.retirement(sys.argv[2])\n"
                 "print(json.dumps([time.monotonic() - started, cpu() - used, summary]))\n")
        env = dict(self.env)
        env.pop("PYTHONDONTWRITEBYTECODE")
        runs = []
        for _ in range(4):  # the first run may compile tasks.py; the best of the others is the steady cost
            result = subprocess.run([sys.executable, "-c", probe, str(WATCH.parent), self.T4T], capture_output=True,
                                    text=True, env=env, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            wall, cpu, summary = json.loads(result.stdout)
            self.assertEqual(len(summary["retire"]), 4 + added)
            runs.append((round(wall, 3), round(cpu, 3)))
        load, cores = os.getloadavg()[0], os.cpu_count() or 1
        sys.stderr.write("retirement part, 1,100 task dirs and 30 terminals: (wall s, cpu s) %r; load %.1f on %d cores\n"
                         % (runs, load, cores))
        self.assertLess(min(cpu for _, cpu in runs[1:]), 0.5, runs)
        if load <= cores:
            self.assertLess(min(wall for wall, _ in runs[1:]), 0.5, runs)


class HookSuiteTest(unittest.TestCase):
    """Run the hook-side suite here, so the CI ledger step covers both hooks too."""

    def test_guard_hooks(self):
        hooks = WATCH.resolve().parents[3] / "hooks"
        result = subprocess.run(["bash", str(hooks / "test-warn-cos-unarmed-watch.sh"),
                                 str(hooks / "warn-cos-unarmed-watch.rb"), str(hooks / "post-compact-remind.rb"),
                                 str(WATCH)], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-1000:])
        self.assertRegex(result.stdout, r"passed=\d+ failed=0")

    def test_retirement_hook(self):
        """T34-T40: warn-cos-retirement-due.rb against the real watch.py and tasks.py and a fake hc."""
        hooks, scripts = WATCH.resolve().parents[3] / "hooks", WATCH.resolve().parent
        with tempfile.TemporaryDirectory() as extra:
            # The suite, a file of the setup repository, copies only scripts/*.py and clears the environment. On a
            # Python without tomllib placement.py also needs tomli/, so the suite gets a python3 that finds it. A
            # release has the directory (tests/cos/test_deploy_list.py).
            shutil.copytree(scripts / "tomli", Path(extra) / "tomli", ignore=shutil.ignore_patterns("__pycache__"))
            python = Path(extra) / "python3"
            python.write_text("#!/bin/sh\nPYTHONPATH=%s exec %s \"$@\"\n" % (shlex.quote(extra), shlex.quote(sys.executable)))
            python.chmod(0o755)
            env = dict(os.environ, PATH=extra + os.pathsep + os.environ["PATH"])
            result = subprocess.run(["bash", str(hooks / "test-warn-cos-retirement-due.sh"),
                                     str(hooks / "warn-cos-retirement-due.rb"), str(scripts)],
                                    capture_output=True, text=True, timeout=600, env=env)
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-1000:])
        self.assertRegex(result.stdout, r"passed=\d+ failed=0")



# ---------------------------------------------------------------------------------------------------------
# The same cases against remote-inproc (ledger design 13, M7): the client config selects "reads": "remote",
# every task.json is mirrored into the in-process service before watch.py runs (as the dual write does), and
# each `run` must have read its live set through the read function (reads.json), not fallen back to files.

class RemoteInproc:
    status_reads_nothing = False

    def setUp(self):
        super().setUp()
        import test_ledger_reads
        folder = self.base / "service"
        folder.mkdir(mode=0o700)
        self.service = test_ledger_reads.Service(folder, self.state)
        self.env.update(self.service.env())

    def check_read(self):
        """The read function answered; a fixture the kernel refuses to mirror (two attempts in one pane, say)
        is unknown to it, and only that task was read from its file."""
        read = self.service.reads("watch")
        self.assertIsNotNone(read, "watch.py run read nothing through the service")
        if self.service.parked():   # a refused change to a task the service holds: the files answer
            self.assertEqual((read["source"], read["reason"]), ("files", "outbox"), read)
        else:
            refused = {name for name in self.service.refused if (self.state / name / "task.json").exists()}
            self.assertEqual((read["source"], read["reason"], read["missing"] - read["diverged"]),
                             ("remote", None, len(refused)), read)
        feed = json.loads((self.service.client_state / ("feed-" + OWNER.replace(":", "_").replace("#", "_")
                                                        + ".json")).read_text())
        self.assertEqual((feed["controller"], feed["stale"]), (OWNER, read["source"] != "remote"), feed)

    def run_watch(self, *extra, **options):
        self.service.sync()
        result = super().run_watch(*extra, **options)
        self.check_read()
        return result

    def start(self):
        self.service.sync()
        process = super().start()
        self.check_read()
        return process

    def status(self, *extra):
        self.service.sync()
        before = (self.service.client_state / "reads.json").read_bytes() \
            if (self.service.client_state / "reads.json").exists() else None
        result = super().status(*extra)
        if self.status_reads_nothing:   # no `run` of this case is alive meanwhile
            after = (self.service.client_state / "reads.json").read_bytes() \
                if (self.service.client_state / "reads.json").exists() else None
            self.assertEqual(after, before, "watch.py status never reads through the service")
        return result


class RemoteInprocRunWakeTest(RemoteInproc, RunWakeTest):
    pass


class RemoteInprocPullRequestWindowTest(RemoteInproc, PullRequestWindowTest):
    pass


class RemoteInprocRunRecordTest(RemoteInproc, RunRecordTest):
    pass


class RemoteInprocStatusTest(RemoteInproc, StatusTest):
    status_reads_nothing = True


class RemoteStoreAndEnvelopeTest(unittest.TestCase):
    def setUp(self):
        import shutil
        self.base = Path(tempfile.mkdtemp(prefix="cos-watch-remote-"))
        self.addCleanup(shutil.rmtree, self.base)

    def test_remote_store_watched_attempts_and_file_item_use_service(self):
        import item_store
        import ledger_import
        import test_remote_store as trs
        import watch
        host = trs.Host(self.base, "remote")
        tid = "0123456789abcdef"
        live = {
            **trs.new_task(tid, owner="hc:default#t1"),
            "state": "running",
            "attempts": [{"number": 1, "nonce": "a" * 16, "route": "hc", "terminal_id": "t1"}],
        }
        stale = {**live, "state": "accepted"}
        seed = self.base / "seed"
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
            watched = watch.watched_attempts(s, "hc:default#t1")
            item = watch.file_item(s, tid)
        self.assertEqual(len(watched), 1)
        self.assertEqual(watched[0]["task"], tid)
        self.assertIsNotNone(item)
        self.assertEqual(item["task"], tid)

    def test_already_received_or_invalidated_envelope_does_not_wake(self):
        import hashlib
        import watch
        root = self.base / "state"
        root.mkdir()
        tid = "0123456789abcdef"
        tdir = root / tid
        tdir.mkdir()
        env_path = tdir / "envelope-1.json"
        old_bytes = b'{"task":"0123456789abcdef","attempt":1,"status":"done"}\n'
        env_path.write_bytes(old_bytes)
        old_sha = hashlib.sha256(old_bytes).hexdigest()
        for field in ("envelope_sha256", "invalidated_envelope_sha256"):
            with self.subTest(field=field):
                task = {
                    "id": tid, "owner": OWNER, "state": "running",
                    "attempts": [{"number": 1, "nonce": "a" * 16, "route": "agent",
                                  **({field: [old_sha]} if field == "invalidated_envelope_sha256" else {})}],
                    **({field: old_sha} if field == "envelope_sha256" else {}),
                }
                (tdir / "task.json").write_text(json.dumps(task), encoding="utf-8")
                s = watch.ledger_store.FileStore(root)
                item = watch.live_item(task, tid)
                self.assertFalse(watch.has_new_file(s, item, set()))
                self.assertIsNone(watch.file_wake(s, item, set(), {}))
        new_bytes = b'{"task":"0123456789abcdef","attempt":1,"status":"done","v":2}\n'
        env_path.write_bytes(new_bytes)
        self.assertTrue(watch.has_new_file(s, item, set()))
        self.assertEqual(watch.file_wake(s, item, set(), {}), f"envelope {tid} attempt 1")


if __name__ == "__main__":
    unittest.main()
