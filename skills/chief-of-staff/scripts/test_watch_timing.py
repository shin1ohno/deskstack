"""When watch.py run notices things (a fake clock), what its sweep can do to it, and what it parses.

The loop runs in this process with time.monotonic and time.sleep replaced, so every time below is exact: a fixture
change is made at its moment of the fake clock, and the exit is read off the same clock."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

import ledger_client
import ledger_store
import pr_gate
import test_ledger_reads
import watch
from test_watch import OTHER, OWNER, WatchCase

MINE, SECOND = "a1" * 8, "b2" * 8
SCRIPTS = Path(watch.__file__).resolve().parent


class Clock:
    """time.monotonic and time.sleep over a list of (moment, change) fixture events."""

    def __init__(self, events):
        self.now, self.events = 0.0, sorted(events, key=lambda event: event[0])

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        end = self.now + max(seconds, 1e-6)
        while self.events and self.events[0][0] <= end:
            self.now, change = self.events.pop(0)
            change()
        self.now = end


class TimingCase(WatchCase):
    def setUp(self):
        super().setUp()
        environment = {"COS_STATE_DIR": str(self.state), "COS_LEDGER_CONFIG": str(self.base / "no-client-config.json"),
                       "COS_LEDGER_STATE": str(self.base / "client-state")}
        patch = mock.patch.dict(os.environ, environment)
        patch.start()
        self.addCleanup(patch.stop)
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):   # wait() installs its own
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))

    def wait(self, *events, max_seconds=3600):
        """(the wake line, the moment of the exit) of `run` before its sweep, with its default 30 s interval."""
        clock, out = Clock(events), io.StringIO()
        args = argparse.Namespace(owner=OWNER, max_seconds=max_seconds, interval=30)
        self.clock = clock
        with mock.patch.object(time, "monotonic", clock.monotonic), mock.patch.object(time, "sleep", clock.sleep), \
                contextlib.redirect_stdout(out):
            self.assertEqual(watch.wait(args), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        return lines[0], clock.now

    def assertWithinASecond(self, moment, event):
        self.assertGreaterEqual(moment, event)
        self.assertLessEqual(round(moment - event, 3), 1.0, "noticed %.1f s after it happened" % (moment - event))

    def envelope(self, task_id, attempt=1):
        (self.state / task_id / ("envelope-%d.json" % attempt)).write_text("{}")

    def recorded_tasks(self):
        return [item["task"] for item in json.loads(self.record_file().read_text())["tasks"]]


class NoticeTest(TimingCase):
    def test_an_envelope_wakes_within_a_second(self):
        self.task(MINE, route="agent")
        line, moment = self.wait((5.4, lambda: self.envelope(MINE)))
        self.assertEqual(line, "wake: envelope %s attempt 1" % MINE)
        self.assertWithinASecond(moment, 5.4)

    def test_an_inbox_message_wakes_within_a_second_and_a_step_does_not(self):
        folder = self.task(MINE, route="agent")
        line, moment = self.wait((3.2, lambda: self.message(folder, "1-1-00000001.json", "step")),
                                 (17.3, lambda: self.message(folder, "1-2-00000002.json", "question")))
        self.assertEqual(line, "wake: question from %s attempt 1" % MINE)
        self.assertWithinASecond(moment, 17.3)

    def test_a_pull_request_event_wakes_within_a_second(self):
        self.task(MINE, route="agent")
        event = {"action": "closed", "url": "https://github.com/o/r/pull/7", "reason": "red", "task": MINE}
        line, moment = self.wait((44.5, lambda: pr_gate.notify(ledger_store.open(self.state), OWNER, event)))
        self.assertEqual(line, "wake: pull request closed https://github.com/o/r/pull/7 (red; task %s)" % MINE)
        self.assertWithinASecond(moment, 44.5)

    def test_a_new_task_is_watched_within_thirty_seconds_and_then_every_second(self):
        self.task(MINE, route="agent")
        seen = []
        line, moment = self.wait((5, lambda: self.task(SECOND, route="agent")),
                                 (30.5, lambda: seen.extend(self.recorded_tasks())),
                                 (32.2, lambda: self.envelope(SECOND)))
        self.assertEqual(seen, [MINE, SECOND])
        self.assertEqual(line, "wake: envelope %s attempt 1" % SECOND)
        self.assertWithinASecond(moment, 32.2)

    def test_a_task_handed_over_is_dropped_within_thirty_seconds(self):
        self.task(MINE, route="agent")
        line, moment = self.wait((10, lambda: self.task(MINE, route="agent", owner=OTHER)))
        self.assertEqual((line, moment), ("wake: no live attempts for " + OWNER, 30))

    def test_the_envelope_of_a_task_handed_over_ends_the_watch_but_is_not_reported(self):
        self.task(MINE, route="agent")
        line, moment = self.wait((10, lambda: self.task(MINE, route="agent", owner=OTHER)),
                                 (12.3, lambda: self.envelope(MINE)))
        self.assertEqual(line, "wake: no live attempts for " + OWNER)
        self.assertWithinASecond(moment, 12.3)

    def test_a_message_of_an_attempt_started_since_the_last_ledger_read_is_not_lost(self):
        folder = self.task(MINE, route="agent")
        attempts = [{"number": 1, "route": "agent", "nonce": "0" * 16, "ended_at": "2026-12-01T00:00:00+00:00"},
                    {"number": 2, "route": "agent", "nonce": "2" * 16}]
        line, moment = self.wait((10, lambda: self.task(MINE, attempts=attempts)),
                                 (12.1, lambda: self.message(folder, "2-1-00000001.json", "done", attempt=2,
                                                             nonce="2" * 16)))
        self.assertEqual(line, "wake: done from %s attempt 2" % MINE)
        self.assertWithinASecond(moment, 12.1)

    def test_a_message_of_an_attempt_started_during_a_full_look_is_not_lost(self):
        """The retry and its report land while the 30 s look waits for another task's terminal."""
        self.task(MINE, route="hc", terminal="t5")
        folder = self.task(SECOND, route="agent")
        landed = []

        def condition(_terminal):
            if self.clock.now >= 30 and not landed:
                landed.append(self.clock.now)
                self.task(SECOND, attempts=[
                    {"number": 1, "route": "agent", "nonce": "0" * 16, "ended_at": "2026-12-01T00:00:00+00:00"},
                    {"number": 2, "route": "agent", "nonce": "2" * 16}])
                self.message(folder, "2-1-00000001.json", "done", attempt=2, nonce="2" * 16)
            return "ok"
        with mock.patch.object(watch, "terminal_condition", condition):
            line, moment = self.wait(max_seconds=300)
        self.assertEqual(line, "wake: done from %s attempt 2" % SECOND)
        self.assertWithinASecond(moment, landed[0])

    def test_the_watch_expires_on_time_and_does_not_hold_a_late_report_until_then(self):
        self.task(MINE, route="agent")
        self.assertEqual(self.wait(max_seconds=45.9), ("wake: heartbeat after 45 s", 45.9))
        line, moment = self.wait((43.6, lambda: self.envelope(MINE)), max_seconds=45.9)
        self.assertEqual(line, "wake: envelope %s attempt 1" % MINE)
        self.assertWithinASecond(moment, 43.6)

    def test_the_ledger_and_the_terminals_are_still_asked_every_thirty_seconds_and_at_expiry(self):
        self.task(MINE, route="hc", terminal="t5")
        listed, asked = [], []
        names = ledger_store.FileStore.task_names

        def task_names(store):
            listed.append(round(self.clock.now, 3))
            return names(store)

        def condition(_terminal):
            asked.append(round(self.clock.now, 3))
            return "ok"
        with mock.patch.object(ledger_store.FileStore, "task_names", task_names), \
                mock.patch.object(watch, "terminal_condition", condition):
            self.wait(max_seconds=95)
        self.assertEqual(asked, [0, 30, 60, 90, 95])
        self.assertEqual(listed, asked, "the ledger is read once for each round, the first included")


# `python3 -c` as the watcher: watch.py with a short sweep timeout, and COS_PR_GATE or PATCH as the sweep.
DRIVER = """import os, sys, threading, time
sys.path.insert(0, sys.argv[1])
import pr_gate, watch
watch.SWEEP_TIMEOUT = 1
exec(os.environ.get("PATCH", ""))
sys.exit(watch.main(["run", "--owner", sys.argv[2], "--max-seconds", "60"]))
"""
GATE = """import os, sys, threading, time
class Env:
    pass
def sweep(env, owner):
    open(os.environ["SWEEP_PID"], "w").write(str(os.getpid()))
    print("noise on stdout", flush=True)
    print("noise on stderr", file=sys.stderr, flush=True)
    %s
if __name__ == "__main__":
    sweep(Env(), sys.argv[3])
"""
HANGS = {"blocked call": "time.sleep(600)",
         "swallowed exceptions": "\n    while True:\n        try:\n            time.sleep(600)\n"
                                 "        except BaseException:\n            pass",
         "a thread the interpreter would wait for": "threading.Thread(target=time.sleep, args=(600,), "
                                                    "daemon=False).start(); time.sleep(600)"}


class SweepIsolationTest(WatchCase):
    """The sweep runs inside the watcher; whatever it does, the wake line comes out and the watcher exits 0."""

    def run_driver(self, **environment):
        folder = self.task(MINE, route="agent")
        (folder / "envelope-1.json").write_text("{}")
        pid_file = self.base / "sweep.pid"
        env = dict(self.env, SWEEP_PID=str(pid_file), COS_LEDGER_CONFIG=str(self.base / "absent.json"), **environment)
        started = time.monotonic()
        process = subprocess.Popen([sys.executable, "-c", DRIVER, str(SCRIPTS), OWNER], env=env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        out, err = process.communicate(timeout=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(process.returncode, 0, err)
        self.assertFalse(self.record_file().exists())
        inside = pid_file.exists() and int(pid_file.read_text()) == process.pid
        return out.splitlines(), err, inside

    def gate(self, body):
        path = self.base / "stand-in-gate.py"
        path.write_text(GATE % body)
        return str(path)

    def test_a_sweep_that_raises_still_leaves_the_wake_reason(self):
        for body in ("raise RuntimeError('x')", "raise SystemExit(7)", "raise KeyboardInterrupt", "return {}"):
            with self.subTest(body=body):
                lines, err, inside = self.run_driver(COS_PR_GATE=self.gate(body))
                self.assertEqual(lines, ["wake: envelope %s attempt 1" % MINE, "sweep: failed (exit 1)"])
                self.assertEqual(err, "")
                self.assertTrue(inside, "the sweep ran in another process")

    def test_a_sweep_that_hangs_still_leaves_the_wake_reason(self):
        for name, body in HANGS.items():
            with self.subTest(hang=name):
                lines, err, inside = self.run_driver(COS_PR_GATE=self.gate(body))
                self.assertEqual(lines, ["wake: envelope %s attempt 1" % MINE, "sweep: failed (TimeoutExpired)"])
                self.assertEqual(err, "")
                self.assertTrue(inside, "the sweep ran in another process")

    def test_the_real_gate_is_the_sweep_and_its_failure_is_reported(self):
        lines, _err, _inside = self.run_driver()
        self.assertEqual(lines, ["wake: envelope %s attempt 1" % MINE])   # an empty sweep prints nothing
        lines, _err, _inside = self.run_driver(PATCH="def broken(env, owner):\n    raise OSError('x')\n"
                                                     "pr_gate.sweep = broken")
        self.assertEqual(lines, ["wake: envelope %s attempt 1" % MINE, "sweep: failed (exit 1)"])


class UnusableGateTest(WatchCase):
    """A pr_gate.py that cannot be loaded, or has no matching_tasks, costs the sweep and never the wake line."""

    def test_the_wake_line_comes_out_whatever_state_pr_gate_is_in(self):
        folder = self.base / "service"
        folder.mkdir(mode=0o700)
        (self.task(MINE, route="agent") / "envelope-1.json").write_text("{}")
        source = (SCRIPTS / "pr_gate.py").read_text()
        self.assertIn("def matching_tasks(", source)
        gates = {"syntax error": "def broken(:\n", "raises": "raise RuntimeError('x')\n", "absent": None,
                 "older": source.replace("def matching_tasks(", "def renamed(")}
        for reads in ("files", "remote"):
            service = test_ledger_reads.Service(folder, self.state, reads=reads)
            service.sync()
            for name, text in gates.items():
                with self.subTest(reads=reads, gate=name):
                    scripts = self.base / ("%s %s" % (reads, name))
                    shutil.copytree(SCRIPTS, scripts,
                                    ignore=shutil.ignore_patterns("test_*", "__pycache__", "pr_gate.py"))
                    if text is not None:
                        (scripts / "pr_gate.py").write_text(text)
                    done = subprocess.run([sys.executable, str(scripts / "watch.py"), "run", "--owner", OWNER,
                                           "--max-seconds", "5"], env=dict(self.env, **service.env()),
                                          capture_output=True, text=True, timeout=60)
                    lines = done.stdout.splitlines()
                    self.assertEqual((done.returncode, lines[:1]), (0, ["wake: envelope %s attempt 1" % MINE]),
                                     done.stderr)
                    if name != "older":
                        self.assertEqual(lines[1:], ["sweep: failed (exit 1)"])


class OwnTasksOnlyTest(WatchCase):
    """With remote reads, watch and sweep parse only records that can matter to the owner, and miss none."""

    def setUp(self):
        super().setUp()
        folder = self.base / "service"
        folder.mkdir(mode=0o700)
        self.service = test_ledger_reads.Service(folder, self.state)
        patch = mock.patch.dict(os.environ, dict(self.service.env(), COS_STATE_DIR=str(self.state)))
        patch.start()
        self.addCleanup(patch.stop)
        self.task(MINE, terminal="t1")
        self.others = ["c%015x" % index for index in range(20)]
        for index, name in enumerate(self.others):
            self.task(name, terminal="t%d" % (100 + index), owner=OTHER)
        self.store = ledger_store.open(self.state)

    def arm(self, name, number):
        path = self.state / name / "task.json"
        task = json.loads(path.read_text())
        task["pr"] = [{"url": "https://github.com/o/r/pull/%d" % number, "number": number, "repo": "o/r",
                       "head": "c" * 40, "deadline_at": "2026-12-08T06:10:00+00:00", "merge_mode": "controller",
                       "branch": "fix/x", "added_at": "2026-12-08T06:00:00+00:00"}]
        path.write_text(json.dumps(task, ensure_ascii=False, indent=2))

    def watched(self):
        """The tasks `run` watches, checked against the files; and how many cached records the read parsed."""
        self.service.sync()
        parsed = []
        entry = ledger_client.CacheFile.entry

        def counted(cache, task_id):
            if task_id in cache.raw and task_id not in cache.parsed:
                parsed.append(task_id)
            return entry(cache, task_id)
        with mock.patch.object(ledger_client.CacheFile, "entry", counted):
            items = watch.watched_attempts(self.store, OWNER)
        self.assertEqual(self.service.reads("watch")["source"], "remote", self.service.reads("watch"))
        self.assertEqual(items, watch.live_attempts(self.store, OWNER))
        return [item["task"] for item in items], len(parsed)

    def test_a_warm_read_parses_only_the_owners_records(self):
        self.assertEqual(self.watched()[0], [MINE])
        self.assertEqual(self.watched(), ([MINE], 1))

    def test_tasks_that_become_the_owners_are_found_at_the_next_read(self):
        self.watched()
        self.task(self.others[3], terminal="t103")                                # handed over, told to the service
        self.assertEqual(self.watched()[0], [MINE, self.others[3]])
        self.task(self.others[4], terminal="t104")                                # handed over in the file alone
        items = watch.watched_attempts(self.store, OWNER)
        self.assertEqual([item["task"] for item in items], [MINE, self.others[3], self.others[4]])
        self.task(SECOND, terminal="t2")                                          # new, and unknown to the service
        items = watch.watched_attempts(self.store, OWNER)
        self.assertEqual([item["task"] for item in items], [MINE, SECOND, self.others[3], self.others[4]])
        self.task(MINE, terminal="t1", owner=OTHER)
        self.assertEqual([item["task"] for item in watch.watched_attempts(self.store, OWNER)],
                         [SECOND, self.others[3], self.others[4]])

    def test_the_sweep_candidates_equal_those_of_the_files(self):
        self.arm(MINE, 1)
        self.arm(self.others[0], 2)
        self.service.sync()
        expected = [(task["id"], entry["number"]) for task, entry in pr_gate.armed_entries(self.store)]
        self.assertEqual(expected, [(MINE, 1), (self.others[0], 2)])
        for _ in ("cold", "warm"):
            found = pr_gate.armed_entries(self.store, remote=True)
            self.assertEqual([(task["id"], entry["number"]) for task, entry in found], expected)
            self.assertEqual(self.service.reads("pr-gate-sweep")["source"], "remote")
            found = pr_gate.armed_entries(self.store, remote=True, owner=OWNER)
            self.assertIn((MINE, 1), [(task["id"], entry["number"]) for task, entry in found])
        self.assertEqual([task["id"] for task, _entry in found], [MINE])   # warm: the other owner's is not parsed
        self.arm(self.others[1], 3)                                        # a file the service has not seen yet
        self.assertEqual([entry["number"] for _task, entry in pr_gate.armed_entries(self.store, remote=True)],
                         [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
