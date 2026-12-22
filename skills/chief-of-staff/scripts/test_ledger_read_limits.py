"""What a remote read may cost, and whom its failures may reach.

- A task the service does not know is asked once, then again only when the feed names it or its answer is a day
  old; the file answers for it meanwhile.
- A read that runs out of its own budget falls back with reason "budget" and opens no breaker. A read that the
  service fails opens the reads' own breaker, never the mirror's.
- `reads warm` goes on past slow calls and stops when the service stops answering.
- A task that the service needs longer for than one read request may take is answered by its file. It opens no
  breaker, later reads do not wait for it, and `reads warm` gives it the time it needs. The first request of a read
  may take twice as long, for a function that was idle. (59b3e67d3de94395 on lab-dev, 125 events and 80 KB,
  took 485-616 ms: it stopped the remote reads of 2026-12-15.)
- Finding the tasks lists the ledger root once, not every task directory.
- A read never refreshes the controller's session: a process of its own does, ahead of the expiry.

The requests are real (RemoteLedger: signing, the deadline, the error mapping) against a fake function URL opener.
The AWS CLI is a script on PATH, so no case leaves the host.
"""

import contextlib
import functools
import io
import itertools
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_creds  # noqa: E402
import ledger_client  # noqa: E402
import ledger_store  # noqa: E402
import sigv4  # noqa: E402
from test_ledger_client import CONFIG, CREDS, FixedCredentials, Reply, http_error  # noqa: E402

DAY = 86400.0


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def task_id(number):
    return f"{number:016x}"


class ReadFunction:
    """The function URLs as RemoteLedger's opener sees them: `changes`, `task` and `submit` over dicts.

    slow(op, task) -> True leaves that request unanswered for longer than it may take; refuse(op, task) -> True
    fails it at once; late(op, task) is how many seconds the answer takes: it arrives, or the socket times out
    first, as http.client raises it. asked lists the requests in order: the task id of a `task`, else the operation."""

    def __init__(self, known):
        self.known, self.named, self.asked, self.timeouts = dict(known), [], [], []
        self.slow = self.refuse = lambda op, task: False
        self.late = lambda op, task: 0.0
        self.more = 0   # how many `changes` answers say that the feed has another page

    def __call__(self, request, timeout=None):
        body = json.loads(request.data)
        op, task = body["op"], body.get("task_id")
        self.asked.append(task if op == "task" else op)
        self.timeouts.append(timeout)
        if self.refuse(op, task):
            raise urllib.error.URLError("connection refused")
        if self.slow(op, task):
            time.sleep(timeout + 0.2)
            raise urllib.error.URLError("timed out")
        wait = self.late(op, task)
        time.sleep(min(wait, timeout))
        if wait > timeout:
            raise TimeoutError("The read operation timed out")
        if op == "changes":
            named, self.named = self.named, []
            result = {"changes": [{"task": name} for name in named], "cursor": {"ms": 1, "seen": []}}
            if self.more:
                self.more -= 1
                result["cursor"]["more"] = True
        elif op == "task":
            if task not in self.known:
                raise http_error(request.full_url, 422, {"error": "rejected", "detail": "unknown task"})
            result = self.known[task]
        else:
            result = {"ok": True}
        return Reply(json.dumps({"result": result}).encode())

    def take(self):
        asked, self.asked = self.asked, []
        return asked


AWS = """#!/bin/sh
echo "$*" >> "$AWS_LOG"
for _ in $(seq 1 600); do [ -e "$AWS_GATE" ] && break; sleep 0.05; done
[ -z "$AWS_STDIN" ] || cat >> "$AWS_LOG"
echo "the login session has expired" >&2
exit 255
"""


class Case(unittest.TestCase):
    """Five tasks in a files ledger; the service knows tasks 0 and 1. The controller's session is cached and fresh,
    and the AWS CLI on PATH logs its arguments, waits for the gate file, logs its input too if AWS_STDIN is
    set, and fails: the login has expired."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        os.chmod(self.base, 0o700)
        self.root, self.state = self.base / "ledger", self.base / "client-state"
        self.tasks = {}
        for number in range(5):
            task = {"id": task_id(number), "owner": "hc:default#t1", "topic": f"課題 {number}"}
            folder = self.root / task["id"]
            folder.mkdir(parents=True)
            (folder / "task.json").write_text(json.dumps(task))
            self.tasks[task["id"]] = task
        self.ids = sorted(self.tasks)
        self.known, self.unknown = self.ids[:2], self.ids[2:]
        self.config = {**CONFIG, "reads": "remote", "ledger_root": str(self.root)}
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(self.config))
        self.log, self.gate, tools = self.base / "aws.log", self.base / "gate", self.base / "bin"
        tools.mkdir()
        (tools / "aws").write_text(AWS)
        (tools / "aws").chmod(0o700)
        patch = mock.patch.dict(os.environ, {
            "COS_LEDGER_CONFIG": str(config_path), "COS_LEDGER_STATE": str(self.state), "AWS_LOG": str(self.log),
            "AWS_GATE": str(self.gate), "PATH": f"{tools}:{os.environ['PATH']}"})
        patch.start()
        self.addCleanup(patch.stop)
        self.session(3600)
        self.service = ReadFunction({name: self.tasks[name] for name in self.known})
        self.time = time.time()

    def session(self, seconds_left):
        """The cached controller session, with that much life left."""
        ledger_client.write_private(self.state / "creds" / "controller.json", {
            "role": CONFIG["roles"]["controller"], "session": CONFIG["session_name"],
            "expires": time.time() + seconds_left, "access_key": "AKIDCACHED", "secret_key": "s",
            "session_token": "t"})

    def remote(self):
        return ledger_client.RemoteLedger(CONFIG, FixedCredentials(), opener=self.service)

    def reads(self, **options):
        """A new reader, as a new process would make it; generous limits unless a case sets its own."""
        options = {"budget": 20.0, "call_timeout": 10.0, **options}
        return ledger_client.RemoteReads(self.config, remote_factory=self.remote, now=lambda: self.time, **options)

    def read(self, **options):
        """(found ids, missing ids, what was asked) of one read."""
        reads = self.reads(**options)
        found = reads.tasks(self.ids)
        return sorted(found), sorted(reads.missing), self.service.take()

    def fallback(self, **options):
        """(reason, what was asked) of one read that the files must answer."""
        with self.assertRaises(ledger_client.ReadFallback) as caught:
            self.reads(**options).tasks(self.ids)
        return caught.exception.reason, self.service.take()

    def mirror(self):
        """One task write through the dual write: what the mirror's drain did."""
        before = json.dumps(self.tasks[self.known[0]]).encode()
        after = json.dumps({**self.tasks[self.known[0]], "topic": "Written"}).encode()
        mirror = ledger_client.Mirror(self.config, remote_factory=self.remote, now=lambda: self.time,
                                      budget=60.0, spent={"seconds": 0.0})
        return mirror.task_saved(before, after, "update")

    def warm(self, *options, action="warm"):
        """(exit code, report, what was asked) of `ledger_client.py reads warm --seconds 60`, then options."""
        out = io.StringIO()
        with mock.patch.object(ledger_client, "open_remote", lambda config, **_options: self.remote()), \
                contextlib.redirect_stdout(out):
            code = ledger_client.main(["reads", action, "--root", str(self.root), "--seconds", "60", *options])
        return code, json.loads(out.getvalue()), self.service.take()


class UnknownTaskTests(Case):
    def test_a_task_the_service_does_not_know_is_asked_once(self):
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes", *self.ids]))
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))

    def test_a_registered_task_is_served_as_soon_as_the_feed_names_it(self):
        self.read()
        self.service.known[self.unknown[0]] = self.tasks[self.unknown[0]]
        self.service.named = [self.unknown[0]]
        self.assertEqual(self.read(), (self.ids[:3], self.ids[3:], ["changes", self.unknown[0]]))

    def test_an_answer_a_day_old_is_asked_again_one_per_read(self):
        """ledger_import registers a task without a feed item: only asking again finds it."""
        self.read()
        self.service.known.update(self.tasks)
        self.time += DAY - 1
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))
        self.time += 1
        self.assertEqual(self.read(), (self.ids[:3], self.ids[3:], ["changes", self.unknown[0]]))
        self.assertEqual(self.read(), (self.ids[:4], self.ids[4:], ["changes", self.unknown[1]]))
        self.assertEqual(self.read(), (self.ids, [], ["changes", self.unknown[2]]))

    def test_an_old_answer_confirmed_is_good_for_another_day(self):
        self.read()
        self.time += DAY
        for name in self.unknown:
            self.assertEqual(self.read()[2], ["changes", name])
        self.assertEqual(self.read()[2], ["changes"])

    def test_an_answer_from_a_clock_that_ran_ahead_is_asked_again(self):
        self.read()
        self.time -= 1
        self.assertEqual(self.read()[2], ["changes", self.unknown[0]])

    def test_warm_asks_every_old_answer_again(self):
        self.time -= DAY
        self.read()
        self.service.known.update(self.tasks)
        code, report, asked = self.warm()
        self.assertEqual((code, report["source"], report["tasks"]), (0, "remote", 5))
        self.assertEqual(asked, ["changes", *self.unknown])


class RecordTests(Case):
    """Which record a read serves: the rules around the cache, which the "unknown task" entries must not bend."""

    def entries(self):
        path = self.state / "read-cache" / ledger_client.CACHE_FILE
        return sorted(ledger_client.CacheFile.load(path.read_bytes()).raw) if path.exists() else []

    def test_a_reader_that_stays_counts_each_read_anew(self):
        reads = self.reads()
        for calls in (6, 1):
            reads.tasks(self.ids)
            self.assertEqual((reads.last["calls"], reads.missing, reads.diverged), (calls, self.unknown, []))

    def test_a_directory_that_is_no_task_id_is_never_asked(self):
        self.ids.append("notes")
        self.assertEqual(self.read()[1:], ([*self.unknown, "notes"], ["changes", *self.known, *self.unknown]))

    def test_a_file_that_differs_from_the_service_answers_itself(self):
        name = self.known[0]
        path, task = self.root / name / "task.json", self.tasks[name]
        for content in (json.dumps({**task, "topic": "Edited"}), json.dumps(dict(reversed(task.items()))), "{"):
            path.write_text(json.dumps(task))
            self.read()
            self.assertIn(name, self.entries())
            path.write_text(content)
            reads = self.reads()
            self.assertEqual(sorted(reads.tasks(self.ids)), [self.known[1]], content)
            self.assertEqual((reads.diverged, sorted(reads.missing)), ([name], [name, *self.unknown]))
            self.assertNotIn(name, self.entries())

    def test_any_other_refusal_is_no_unknown_task(self):
        good = self.service

        def service(request, timeout=None):
            if json.loads(request.data)["op"] == "task":
                raise http_error(request.full_url, 422, {"error": "rejected", "detail": "bad task id"})
            return good(request, timeout)
        service.take = good.take
        self.service = service
        self.assertEqual(self.fallback()[0], "refused")
        self.assertEqual(self.entries(), [])

    def test_an_answer_with_another_task_is_refused(self):
        self.service.known[self.known[0]] = self.tasks[self.known[1]]
        self.assertEqual(self.fallback()[0], "error")

    def test_open_remote_asks_through_the_opener_it_is_given(self):
        remote = ledger_client.open_remote(self.config, opener=self.service)
        self.assertEqual(remote.task(self.known[0]), self.tasks[self.known[0]])

    def test_snapshot_gives_the_records_and_warm_is_recorded_under_its_name(self):
        code, report, asked = self.warm(action="snapshot")
        self.assertEqual((code, report["tasks"]), (0, {name: self.tasks[name] for name in self.known}))
        self.assertEqual((report["missing"], asked), (self.unknown, ["changes", *self.ids]))
        self.warm()
        commands = ledger_client.read_json(self.state / "reads.json")["commands"]
        self.assertEqual({name: row["calls"] for name, row in commands.items()}, {"reads-snapshot": 6, "reads-warm": 1})


class BreakerTests(Case):
    def test_running_out_of_budget_is_a_plain_fallback(self):
        self.service.slow = lambda op, task: op == "task"
        self.assertEqual(self.fallback(budget=0.5)[0], "budget")
        self.assertEqual(self.mirror()["sent"], 1)
        self.service.take()
        self.service.slow = lambda op, task: False
        self.assertEqual(self.read()[0], self.known)

    def test_a_request_cut_exactly_at_the_end_of_the_budget_is_the_budgets(self):
        clock = [0.0]

        class Silent:
            """A service that never answers, on a clock that jumps to the end of each wait."""

            def call(self, _function, _op, deadline=None, **_arguments):
                clock[0] = deadline
                raise ledger_client.model.Unavailable("network", "no answer")
        for budget, reason in ((1.0, "budget"), (10.5, "unavailable")):
            reads = ledger_client.RemoteReads(self.config, remote_factory=Silent, clock=lambda: clock[0],
                                              now=lambda: self.time, budget=budget, call_timeout=10.0)
            with self.assertRaises(ledger_client.ReadFallback) as caught:
                reads.tasks(self.ids)
            self.assertEqual(caught.exception.reason, reason)

    def test_a_failure_with_budget_left_is_the_services(self):
        self.service.refuse = lambda op, task: True
        self.assertEqual(self.fallback(budget=20.0), ("unavailable", ["changes"]))

    def test_a_slow_read_call_stops_the_reads_for_a_minute_but_never_the_mirror(self):
        self.service.slow = lambda op, task: op == "changes"
        self.assertEqual(self.fallback(call_timeout=0.1), ("unavailable", ["changes"]))
        self.assertLessEqual(self.service.timeouts[-1], 0.2)   # the first request of a read: twice call_timeout
        self.service.slow = lambda op, task: False
        self.assertEqual(self.mirror()["sent"], 1)
        self.service.take()
        self.assertEqual(self.fallback(), ("breaker", []))
        self.time += 60
        self.assertEqual(self.read()[0], self.known)

    def test_a_mirror_failure_still_stops_the_reads(self):
        ledger_client.Breaker(self.state / "breaker.json", now=lambda: self.time).trip("network")
        self.assertEqual(self.fallback(), ("breaker", []))

    def test_status_shows_both_breakers(self):
        self.mirror()
        self.service.refuse = lambda op, task: True
        self.fallback()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ledger_client.main(["status"])
        status = json.loads(out.getvalue())
        self.assertEqual((status["breaker_open_until"], status["read_breaker_open_until"]), (None, self.time + 60))
        self.assertEqual(list(status["status"]), ["status-hc_default_t1.json"])


class WarmTests(Case):
    def setUp(self):
        super().setUp()
        self.service.known.update(self.tasks)

    def once(self, *names):
        """The service leaves the first request for each of names unanswered."""
        waiting = list(names)

        def slow(op, task):
            name = task if op == "task" else op
            if name in waiting:
                waiting.remove(name)
                return True
            return False
        self.service.slow = slow

    def test_warm_goes_on_past_slow_calls_and_asks_those_tasks_again(self):
        self.once("changes", self.ids[1], self.ids[3])
        code, report, asked = self.warm()
        self.assertEqual((code, report["source"], report["tasks"]), (0, "remote", 5))
        self.assertEqual(asked, ["changes", "changes", *self.ids, self.ids[1], self.ids[3]])
        self.assertEqual(self.read(), (self.ids, [], ["changes"]))

    def test_warm_stops_when_the_service_stops_answering(self):
        self.service.refuse = lambda op, task: True
        code, report, asked = self.warm()
        self.assertEqual((code, report["source"], report["reason"]), (2, "files", "unavailable"))
        self.assertEqual(asked, ["changes"] * 10)

    def test_warm_gives_up_on_a_task_that_never_answers_and_keeps_the_others(self):
        self.service.refuse = lambda op, task: task == self.ids[2]
        for known in (self.tasks, {}):
            with self.subTest(known=len(known)):
                self.service.known = known
                code, report, asked = self.warm("--fresh")
                # Once in its turn, then ten times in a row after the others.
                self.assertEqual((code, report["reason"], asked.count(self.ids[2])), (2, "unavailable", 11))
                self.service.refuse, refuse = (lambda op, task: False), self.service.refuse
                self.time = time.time() + 60
                self.assertEqual(self.read()[2], ["changes", self.ids[2]])
                self.service.refuse = refuse

    def test_an_answer_starts_the_count_of_failures_again(self):
        """Two of three requests fail, twelve in all and never ten in a row; "unknown task" is an answer too."""
        for known in (self.tasks, {}):
            with self.subTest(known=len(known)):
                self.service.known = known
                numbers = itertools.count(1)
                self.service.refuse = lambda op, task, numbers=numbers: next(numbers) % 3 != 0
                code, report, asked = self.warm("--fresh")
                self.assertEqual((code, report.get("tasks"), len(asked)), (0, len(known), 18), report)

    def test_warm_keeps_what_it_fetched_when_its_time_is_over(self):
        self.service.slow = lambda op, task: task == self.ids[4]
        code, report, _asked = self.warm("--seconds", "3")
        self.assertEqual((code, report["source"], report["reason"]), (2, "files", "budget"))
        self.service.slow = lambda op, task: False
        self.assertEqual(self.warm()[2], ["changes", self.ids[4]])

    def test_warm_runs_while_the_reads_breaker_is_open(self):
        ledger_client.Breaker(self.state / "read-breaker.json").trip("network")
        self.assertEqual(self.fallback(), ("breaker", []))
        self.assertEqual(self.warm()[0], 0)

    def test_warm_waits_for_the_mirrors_breaker(self):
        ledger_client.Breaker(self.state / "breaker.json").trip("network")
        code, report, asked = self.warm()
        self.assertEqual((code, report["reason"], asked), (2, "breaker", []))


class SlowTaskTests(Case):
    """Reads with the limits they have in production, and a service that takes its time over some requests."""

    SLOW = 0.7   # seconds: longer than a request of a read may take, shorter than the whole read

    def setUp(self):
        super().setUp()
        self.service.known.update(self.tasks)
        self.slow_task = self.ids[1]
        self.service.late = lambda op, task: self.SLOW if task == self.slow_task else 0.0
        self.others = [name for name in self.ids if name != self.slow_task]

    def reads(self, **options):
        return ledger_client.RemoteReads(self.config, remote_factory=self.remote, now=lambda: self.time, **options)

    def breaker_opened(self):
        return bool(ledger_client.Breaker(self.state / "read-breaker.json").open_until())

    def test_a_task_slower_than_a_request_may_take_is_answered_by_its_file(self):
        with mock.patch.object(ledger_client, "open_remote", lambda config, **_options: self.remote()):
            found = ledger_store.read_tasks(ledger_store.open(self.root), command="list")
        self.assertEqual(found, [self.tasks[name] for name in self.ids])
        self.assertFalse(self.breaker_opened())
        last = ledger_client.read_json(self.state / "reads.json")["commands"]["list"]
        self.assertEqual((last["source"], last["count"], last["slow_ids"]), ("remote", 4, [self.slow_task]))

    def test_the_next_reads_do_not_wait_for_it_again(self):
        self.assertEqual(self.read(), (self.others, [self.slow_task], ["changes", *self.ids]))
        self.assertEqual(self.read(), (self.others, [self.slow_task], ["changes"]))

    def test_it_is_asked_again_when_the_feed_names_it(self):
        self.read()
        self.service.late = lambda op, task: 0.0
        self.service.named = [self.slow_task]
        self.assertEqual(self.read(), (self.ids, [], ["changes", self.slow_task]))

    def test_it_is_asked_again_after_an_hour(self):
        self.read()
        self.time += 3599
        self.assertEqual(self.read()[2], ["changes"])
        self.time += 1
        self.assertEqual(self.read()[2], ["changes", self.slow_task])
        self.service.late = lambda op, task: 0.0
        self.assertEqual(self.read()[2], ["changes"])
        self.time += 3600
        self.assertEqual(self.read(), (self.ids, [], ["changes", self.slow_task]))

    def test_a_read_with_too_little_time_left_does_not_ask_again(self):
        """Asking could only run the read out of its budget, and the file has the answer."""
        self.read()
        self.time += 3600
        self.assertEqual(self.read(budget=0.4), (self.others, [self.slow_task], ["changes"]))

    def test_warm_gives_it_the_time_it_needs(self):
        self.read()
        code, report, _asked = self.warm()
        self.assertEqual((code, report["source"], report.get("tasks")), (0, "remote", 5), report)
        self.assertFalse(self.breaker_opened())
        self.assertEqual(self.read(), (self.ids, [], ["changes"]))

    def test_warm_ends_without_a_task_slower_than_even_it_waits(self):
        self.service.late = lambda op, task: 30.0 if task == self.slow_task else 0.0
        code, report, asked = self.warm()
        self.assertEqual((code, report["source"], report.get("tasks")), (0, "remote", 4), report)
        self.assertEqual(asked, ["changes", *self.ids, self.slow_task])
        self.assertFalse(self.breaker_opened())
        self.time = time.time()   # warm ran on the real clock
        self.assertEqual(self.read()[2], ["changes"])

    def test_warm_still_stops_when_the_service_falls_silent(self):
        self.service.late = lambda op, task: 30.0 if op == "task" else 0.0
        with mock.patch.object(ledger_client, "WARM_GIVE_UP", 3):
            code, report, asked = self.warm()
        self.assertEqual((code, report["reason"], len(asked)), (2, "unavailable", 4))
        self.assertTrue(self.breaker_opened())

    def test_the_first_request_may_find_the_function_idle(self):
        self.service.late = lambda op, task: self.SLOW if op == "changes" else 0.0
        self.assertEqual(self.read(), (self.ids, [], ["changes", *self.ids]))
        self.assertFalse(self.breaker_opened())

    def test_a_service_that_never_answers_opens_the_breaker(self):
        self.service.late = lambda op, task: 30.0
        began = time.monotonic()
        self.assertEqual(self.fallback(), ("unavailable", ["changes"]))
        self.assertLess(time.monotonic() - began, 2.0)
        self.assertEqual(self.fallback(), ("breaker", []))

    def test_a_service_that_falls_silent_stops_the_next_read(self):
        """The first read has an answer, so it only runs out of time; the next one has none."""
        self.service.late = lambda op, task: 30.0 if op == "task" else 0.0
        self.assertEqual(self.fallback()[0], "budget")
        self.assertFalse(self.breaker_opened())
        self.service.late = lambda op, task: 30.0
        self.service.take()
        self.assertEqual(self.fallback(), ("unavailable", ["changes"]))
        self.assertTrue(self.breaker_opened())

    def test_a_slow_second_page_of_the_feed_leaves_one_read_to_the_files(self):
        self.read()
        self.service.more, waits = 1, iter([0.0, self.SLOW])
        self.service.late = lambda op, task: next(waits)
        self.assertEqual(self.fallback(), ("slow", ["changes", "changes"]))
        self.assertFalse(self.breaker_opened())

    def test_a_task_request_the_service_fails_opens_the_breaker(self):
        self.service.refuse = lambda op, task: task == self.slow_task
        self.assertEqual(self.fallback(), ("unavailable", ["changes", *self.ids[:2]]))
        self.assertTrue(self.breaker_opened())
        self.assertIn(f"task {self.slow_task}", ledger_client.read_json(self.state / "reads.json")["last"]["detail"])


LISTINGS = """
import os, sys
sys.path.insert(0, sys.argv[1])
import ledger_client, ledger_store
root, listed = os.path.realpath(sys.argv[2]), []
def hook(event, arguments):
    if event in ("os.listdir", "os.scandir"):
        path = os.path.realpath(arguments[0])
        if path == root or path.startswith(root + os.sep):
            listed.append(path)
sys.addaudithook(hook)
store = ledger_store.FileStore(root)
for find in (lambda: ledger_client.task_ids(root), lambda: [path.name for path in store.task_dirs()],
             lambda: [task["id"] for task in store.iter_tasks()],
             lambda: sorted(task["id"] for task in store.iter_tasks(ordered=False))):
    listed.clear()
    print(len(find()), listed == [root])
"""


class ScanTests(Case):
    def finders(self, root):
        store = ledger_store.FileStore(root)
        return {"task_ids": ledger_client.task_ids(root), "task_dirs": [path.name for path in store.task_dirs()],
                "iter_tasks": [task["id"] for task in store.iter_tasks(skip_unreadable=True)]}

    def test_finding_the_tasks_lists_the_root_once_and_no_task_directory(self):
        done = subprocess.run([sys.executable, "-c", LISTINGS, str(HERE), str(self.root)], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual((done.stdout.splitlines(), done.stderr), (["5 True"] * 4, ""))

    def test_every_entry_with_a_task_json_is_found_in_name_order(self):
        (self.root / "journal").mkdir()
        (self.root / "config.json").write_text("{}")
        (self.root / ".hidden").mkdir()
        (self.root / ".hidden" / "task.json").write_text(json.dumps({"id": ".hidden"}))
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "task.json").write_text(json.dumps({"id": "linked"}))
        (self.root / "linked").symlink_to(elsewhere)
        (self.root / "dangling").mkdir()
        (self.root / "dangling" / "task.json").symlink_to(self.base / "nowhere")
        found = self.finders(self.root)
        names = [".hidden", *self.ids, "dangling", "linked"]
        self.assertEqual(found, {"task_ids": names, "task_dirs": names,
                                 "iter_tasks": [".hidden", *self.ids, "linked"]})

    def test_a_root_that_is_not_there_holds_no_tasks(self):
        self.assertEqual(self.finders(self.base / "absent"), {"task_ids": [], "task_dirs": [], "iter_tasks": []})


class SessionTests(Case):
    """The reads' own factory (no remote_factory): the cached session, and the process that renews it."""

    def setUp(self):
        super().setUp()
        (self.state / "creds" / "controller.json").unlink()
        (self.state / "creds").rmdir()
        self.addCleanup(self.settle)
        real = ledger_client.RemoteLedger
        self.keys = []

        def ledger(config, credentials, *, opener=None):
            def service(request, timeout=None):
                self.keys.append(dict(request.header_items())["Authorization"].split("Credential=")[1].split("/")[0])
                return self.service(request, timeout)
            return real(config, credentials, opener=service)
        patch = mock.patch.object(ledger_client, "RemoteLedger", ledger)
        patch.start()
        self.addCleanup(patch.stop)

    def settle(self):
        """Let a started refresh end before its directory goes."""
        self.gate.touch()
        deadline = time.monotonic() + 60
        while self.refresh().get("kind") == "started" and time.monotonic() < deadline:
            time.sleep(0.05)

    def refresh(self):
        return ledger_client.read_json(self.state / "refresh.json", {})

    def reads(self, **options):
        return ledger_client.RemoteReads(self.config, budget=20.0, call_timeout=10.0, **options)

    def started(self):
        """The refreshes started so far, once the last one has reached the AWS CLI."""
        deadline = time.monotonic() + 60
        while self.refresh().get("kind") == "started" and not self.log.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.log.read_text().splitlines() if self.log.exists() else []

    @contextlib.contextmanager
    def working_aws(self):
        """Both steps of a refresh answered in this process; yields the bounds they were given. The key of the new
        session is AKIDRENEWED."""
        bounds = []

        def base(_profile, timeout=None):
            bounds.append(timeout)
            time.sleep(0.5)   # long enough for a second refresh to start meanwhile
            return CREDS

        def assume(_base, _role, _name, timeout=None, **_options):
            bounds.append(timeout)
            return aws_creds.Session(sigv4.Credentials("AKIDRENEWED", "s", "t"), time.time() + 3600)
        with mock.patch.object(aws_creds, "RoleSession", functools.partial(aws_creds.RoleSession, base=base,
                                                                           assume=assume)):
            yield bounds

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger_client.main(list(argv))
        return code, json.loads(out.getvalue() or err.getvalue())

    def test_a_read_without_a_fresh_session_falls_back_while_the_refresh_runs(self):
        for left in (None, -10, 299):
            if left is not None:
                self.session(left)
            self.assertEqual(self.fallback(), ("credentials", []))
        # The gate is still closed: the one refresh that the first read started has not ended.
        self.assertEqual(self.started(), ["configure export-credentials --profile pve-bootstrap-ssm --format process"])
        self.assertEqual(self.refresh()["kind"], "started")
        self.assertEqual(self.mirror_breaker(), 0)

    def mirror_breaker(self):
        return ledger_client.Breaker(self.state / "breaker.json").open_until()

    def test_the_refresh_outlives_the_command_that_started_it_and_shares_nothing_with_it(self):
        """The read ends, its captured output too, and a kill of its process group passes the refresh by."""
        command = subprocess.Popen([sys.executable, str(HERE / "ledger_client.py"), "reads", "snapshot", "--root",
                                    str(self.root), "--seconds", "20"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True,
                                   env={**os.environ, "AWS_STDIN": "1"})
        out, err = command.communicate("typed\n", timeout=20)   # the gate is closed: the refresh cannot end yet
        self.assertEqual((json.loads(out)["reason"], err), ("credentials", ""))
        with contextlib.suppress(ProcessLookupError):
            os.killpg(command.pid, signal.SIGKILL)
        self.assertEqual(len(self.started()), 1)
        self.settle()
        self.assertEqual(self.refresh()["kind"], "credentials_expired")
        self.assertNotIn("typed", self.log.read_text())

    def test_a_failed_refresh_is_recorded_and_tried_again_after_a_minute(self):
        self.fallback()
        self.settle()
        self.assertEqual(self.refresh()["kind"], "credentials_expired")
        self.assertEqual(self.cli("status")[1]["refresh"]["kind"], "credentials_expired")
        self.fallback()
        self.assertEqual(self.refresh()["kind"], "credentials_expired")   # nothing was started
        ledger_client.write_private(self.state / "refresh.json", {"open_until": time.time() - 1})
        self.fallback()
        self.settle()
        self.assertEqual(len(self.started()), 2)

    def test_a_session_near_its_end_answers_and_is_renewed_ahead(self):
        self.session(890)
        self.assertEqual(self.read()[0], self.known)
        self.assertEqual(len(self.started()), 1)

    def test_a_session_with_time_left_starts_nothing(self):
        self.session(1000)
        self.assertEqual(self.read()[0], self.known)
        self.assertEqual((self.refresh(), self.started()), ({}, []))

    def test_refresh_renews_the_cached_session_once(self):
        self.session(10)
        with self.working_aws() as bounds:
            self.assertEqual(self.cli("refresh"), (0, {"refreshed": True}))
            self.assertEqual(self.cli("refresh"), (0, {"refreshed": False}))
        self.assertEqual(bounds, [30.0, 30.0])
        self.assertEqual({path.name: path.stat().st_mode & 0o777 for path in (self.state / "creds").iterdir()},
                         {".lock": 0o600, "controller.json": 0o600})
        self.read()
        self.assertEqual(set(self.keys), {"AKIDRENEWED"})

    def test_of_two_refreshes_at_once_one_renews_and_the_other_waits(self):
        answers = []
        with self.working_aws() as bounds:
            threads = [threading.Thread(target=lambda: answers.append(ledger_client.refresh_session(self.config)))
                       for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((sorted(answers), len(bounds)), ([False, True], 2))

    def test_a_session_is_due_under_fifteen_minutes(self):
        now = time.time()
        with self.working_aws(), mock.patch.object(ledger_client.time, "time", lambda: now):
            self.session(900)
            self.assertEqual(self.cli("refresh"), (0, {"refreshed": False}))
            self.session(899)
            self.assertEqual(self.cli("refresh"), (0, {"refreshed": True}))

    def test_a_renewal_closes_the_record_of_a_failure(self):
        ledger_client.write_private(self.state / "refresh.json", {"open_until": time.time() + 60, "kind": "network"})
        with self.working_aws():
            self.cli("refresh")
        self.assertIsNone(self.refresh()["kind"])

    def test_refresh_reports_a_failure(self):
        self.gate.touch()
        code, report = self.cli("refresh")
        self.assertEqual((code, report["detail"].split(":")[0]), (2, "credentials_expired"))
        self.assertEqual(self.refresh()["kind"], "credentials_expired")

    def test_refresh_needs_a_config_that_may_reach_the_service(self):
        self.gate.touch()
        config_path = Path(os.environ["COS_LEDGER_CONFIG"])
        config_path.write_text(json.dumps({**self.config, "boundary": None}))
        code, report = self.cli("refresh")
        self.assertEqual((code, report["detail"].split(":")[0]), (2, "unconfigured"))
        config_path.write_text(json.dumps({**self.config, "transport": "inproc"}))
        self.assertEqual(self.cli("refresh"), (0, {"refreshed": False}))
        self.assertEqual(self.started(), [])

    def test_warm_renews_the_session_before_it_fills_the_cache(self):
        with self.working_aws():
            code, report = self.cli("reads", "warm", "--root", str(self.root), "--seconds", "60")
        self.assertEqual((code, report["tasks"], set(self.keys)), (0, 2, {"AKIDRENEWED"}))

    def test_warm_uses_the_session_it_has_when_the_renewal_fails(self):
        self.gate.touch()
        self.session(800)
        code, report = self.cli("reads", "warm", "--root", str(self.root), "--seconds", "60")
        self.assertEqual((code, report["tasks"], set(self.keys)), (0, 2, {"AKIDCACHED"}))

    def test_warm_without_any_session_falls_back(self):
        self.gate.touch()
        code, report = self.cli("reads", "warm", "--root", str(self.root), "--seconds", "60")
        self.assertEqual((code, report["source"], report["reason"]), (2, "files", "credentials"))


if __name__ == "__main__":
    unittest.main()
