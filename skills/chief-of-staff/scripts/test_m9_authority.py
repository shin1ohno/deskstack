"""tasks.py on a ledger whose service is authoritative (M9 plan d6f96c738c684dad sections 3 and 4, T4).

Every command is a real `tasks.py` or `takeover.py` process. The client config selects backend "remote" on the
in-process test transport, the only way to open it: signed requests answered by lambda_handler over a SQLite store.
A `Machine` is one host: its own ledger root and client state, over a service that two machines may share. Its tasks
are written in dual mode and its config is then switched, as a real switch would go.

- TwoControllerTest: of two processes that save the same task, one succeeds, with no help from the ledger lock.
- CrashTest: a process is killed at each of the five points of section 3, and the next command recovers.
- UnsavedTest: a `new` or `attempt` whose save the service refused or never answered succeeds when it is run again.
- LeaseTest: a controller whose lease was taken is refused, and takes it back only when asked to.
- DispatchTest: the last check before a worker is started asks the service, not the export.
- ReadTest: what lists, the board and prune.py do with an export that is behind and with a service that is down.
- SuitesTest: m9_suites.py, which runs the ledger suites over this backend.
"""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_model as model  # noqa: E402
from item_store import SqliteItemStore  # noqa: E402
from test_ledger_dual import Ledger  # noqa: E402
from test_quota import fixture_caller, waive_skills_gate  # noqa: E402

A, B = "/fixture/socket#w1:p1", "/fixture/socket#w2:p1"
# Runs tasks.py with what COS_M9_TEST asks for: {"log": file of the service requests, "no_lock": true,
# "hold": {"ready": path, "go": path} before the save request, "kill": a point of section 3, "world": a file for the
# calls to the fake terminal server, "intrude": a command to run at its first call after a save, "lose": true for a
# first save whose answer is lost, "down": the service request that no service answers}.
DRIVER = r'''
import json, os, signal, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
ask = json.loads(os.environ.pop("COS_M9_TEST", "{}"))
import fcntl, ledger_client, ledger_store, tasks

def die():
    os.kill(os.getpid(), signal.SIGKILL)

def killed(point):
    if ask.get("kill") == point:
        die()

if ask.get("no_lock"):
    fcntl.flock = lambda *args: None
call = ledger_client.RemoteLedger.call
def recorded(self, function, op, **arguments):
    if ask.get("log"):
        with open(ask["log"], "a") as stream:
            stream.write(op + "\n")
    if op == ask.get("down"):
        raise ledger_client.model.Unavailable("network", "down in the test")
    if op == "submit":
        hold = ask.get("hold")
        if hold:
            open(hold["ready"], "w").close()
            while not os.path.exists(hold["go"]):
                time.sleep(.01)
        killed("before commit")
    answer = call(self, function, op, **arguments)
    if op == "submit":
        ask["saved"] = True
        killed("after commit")
        if ask.pop("lose", None):
            raise ledger_client.model.Unavailable("network", "lost in the test")
    if op == "lease":
        killed("after lease")
    return answer
ledger_client.RemoteLedger.call = recorded
export = ledger_store.FileStore.save_task
def exported(self, task):
    killed("before export")
    return export(self, task)
ledger_store.FileStore.save_task = exported
if ask.get("kill") == "before save":
    tasks.save_task = lambda root, task: die()
if ask.get("world"):
    import placement, test_worker_placement
    world = test_worker_placement.NativeWorld("herdr1")
    def native(argv, *args, **options):
        if argv[-1] not in ("resolve", "verify"):
            if ask.get("saved") and ask.get("intrude"):
                subprocess.run(ask.pop("intrude"), check=True, stdout=subprocess.DEVNULL)
            with open(ask["world"], "a") as stream:
                stream.write(json.dumps(argv) + "\n")
        return world.native(argv, *args, **options)
    placement.native = native
sys.exit(tasks.main(sys.argv[2:]))
'''
# Another host hands the task to a new owner, straight through the store. argv: the scripts directory, its ledger root,
# the task, the new owner, and the task.json of the first host, which must not change by this.
HAND_OVER = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import ledger_store
store = ledger_store.open(sys.argv[2])
task = store.read_task(sys.argv[3])
owner, other = task["owner"], sys.argv[4]
store.claim_lease(other, 0)
try:
    store.claim_lease(owner, 0)
except ValueError as error:
    store.claim_lease(owner, error.current_seq)
task["owner"] = other
task["history"].append({"at": task["updated_at"], "state": task["state"], "note": "Owner handoff: other host",
                        "evidence": [], "handoff": {"from": owner, "to": other}})
store.save_task(task)
assert json.load(open(sys.argv[5]))["owner"] == owner
'''


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class Machine(Ledger):
    """One host. `remote()` switches its ledger to the service, which `service` may share with another host."""

    def __init__(self, base, service=None, backend="dual"):
        Path(base).mkdir(mode=0o700)
        super().__init__(base, backend)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.service = Path(service or self.service)
        self.settings = {**json.loads(self.config.read_text()), "inproc_store": str(self.service)}
        self.down = self.fail_flag
        self.log = self.base / "requests.log"
        self.steps = 0
        self.use(backend)
        self.as_(A)

    def use(self, backend):
        self.config.write_text(json.dumps({**self.settings, "backend": backend}))

    def remote(self):
        self.use("remote")
        return self

    def as_(self, owner):
        """The controller that the caller-context helper proves from now on."""
        self.caller = owner
        self.env["COS_CALLER_CONTEXT"] = fixture_caller(str(self.base), owner, socket="/fixture/socket",
                                                        pane_id=owner.partition("#")[2], terminal_id="controller")
        return self

    def start(self, *argv, **ask):
        ask.setdefault("log", str(self.log))
        return subprocess.Popen([sys.executable, "-c", DRIVER, str(HERE), *waive_skills_gate(argv)],
                                env={**self.env, "COS_M9_TEST": json.dumps(ask)}, text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def tasks(self, *argv, **ask):
        """(exit code, the JSON a command printed). A killed process has the code -9 and prints nothing."""
        return finished(self.start(*argv, **ask))

    def ok(self, *argv, **ask):
        code, answer = self.tasks(*argv, **ask)
        if code:
            raise AssertionError(f"{argv[0]} failed: {answer}")
        return answer

    def script(self, name, *argv):
        done = subprocess.run([sys.executable, str(HERE / name), *argv], env=self.env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)
        return done.returncode, json.loads(done.stdout or done.stderr or "{}")

    def takeover(self, *argv):
        return self.script("takeover.py", *argv)

    def new_arguments(self, *extra):
        self.steps += 1
        return ["new", "--owner", self.caller, "--topic", "Authority fixture", "--cwd", str(self.repo), "--scope",
                "Local edits only", "--acceptance", "Actual test passes", "--contract", "legacy", "--linear-waiver",
                "synthetic fixture", *self.receipt_args(str(self.base) + str(self.steps)), *extra]

    def receipt_args(self, step):
        args = super().receipt_args(step)
        receipt = Path(args[args.index("--owner-request-ref") + 1])
        receipt.write_text(json.dumps({**json.loads(receipt.read_text()), "controller_owner": self.caller}))
        return args

    def new(self, *extra):
        return self.ok(*self.new_arguments(*extra))["task"]["id"]

    def running(self):
        """A task with a running attempt, so that commands can update it."""
        task = self.new()
        self.ok("attempt", task, "--profile", "dev", "--kind", "codex", "--model", "default", "--reason", "Task fit",
                "--route", "herdr1")
        self.ok("bind", task, "--pane", "w1:p9")
        self.ok("update", task, "--state", "running", "--note", "Worker started", "--evidence", "pane output")
        return task

    def export(self, task):
        return self.root / task / "task.json"

    def exported(self, task):
        return json.loads(self.export(task).read_text())

    def requests(self):
        return self.log.read_text().split() if self.log.exists() else []

    def python(self, code, *argv):
        """What code prints as JSON, in a process of this host that has imported tasks."""
        done = subprocess.run([sys.executable, "-c", "import json, sys; sys.path.insert(0, sys.argv[1])\n"
                               "from pathlib import Path\nimport tasks\n" + code, str(HERE), *argv],
                              env=self.env, capture_output=True, text=True, timeout=120)
        if done.returncode:
            raise AssertionError(done.stderr)
        return json.loads(done.stdout)

    def lineage(self, task):
        """The lines of the task's lineage index as (kind, task, nonce), whether the record's head is the line of its
        last event, and whether a quota decision finds the history incomplete."""
        return self.python(
            "root = Path(sys.argv[2]); task = tasks.read_task(root, sys.argv[3])\n"
            "index = tasks.read_lineage_index(root, task['origin'])\n"
            "mine = [head for entry, head in zip(index['entries'], index['heads']) if entry['task_id'] == task['id']]\n"
            "print(json.dumps([[[entry['kind'], entry['task_id'], entry.get('nonce')] for entry in index['entries']],\n"
            "                  mine[-1] == task['lineage']['index_head'],\n"
            "                  tasks.lineage_zero_execution(root, task)['history_incomplete']]))", str(self.root), task)

    # --- the service, read past the client ---

    def items(self, read):
        store = SqliteItemStore(str(self.service))
        try:
            return read(store)
        finally:
            store.close()

    def served(self, task):
        """The service's record and its seq, as another host's client reads them."""
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import ledger_client as c\n"
                "answer = c.open_remote(c.read_config(sys.argv[2])).record(sys.argv[3])\n"
                "print(json.dumps([answer['task'], answer['seq']]))")
        done = subprocess.run([sys.executable, "-c", code, str(HERE), str(self.config), task], env=self.env,
                              capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def epoch(self, owner):
        lease = self.items(lambda store: store.get(*model.lease_key(owner)))
        return lease["epoch"] if lease else None

    def leases(self):
        return {path.name: path.read_bytes() for path in (self.client_state / "leases").glob("*.json")}

    def sources(self, task):
        """The tasks.py command that each event of the task names."""
        pk = model.head_key(task)[0]
        events = self.items(lambda store: list(store.query(pk, prefix="EV#")))
        return [ref["source"] for event in events for ref in json.loads(event["doc"])["refs"]]


def finished(process):
    stdout, stderr = process.communicate(timeout=120)
    if process.returncode == -signal.SIGKILL:
        return process.returncode, None
    try:
        return process.returncode, json.loads(stdout if process.returncode == 0 else stderr)
    except ValueError:
        raise AssertionError(f"exit {process.returncode}: {stdout}{stderr}") from None


def wait_for(path, process):
    ends = time.monotonic() + 60
    while not path.exists():
        if process.poll() is not None or time.monotonic() > ends:
            raise AssertionError(f"{path.name} never came: {finished(process)}")
        time.sleep(.01)


def notes(task):
    return [line["note"] for line in task["history"]]


def has_duplicates(task):
    lines = [json.dumps(line, sort_keys=True) for line in task["history"]]
    return len(lines) != len(set(lines)) or len(notes(task)) != len(set(notes(task)))


class AuthorityCase(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.one = Machine(self.base / "one")

    def other_host(self):
        return Machine(self.base / "two", service=self.one.service, backend="remote")

    def assert_exported(self, machine, task):
        """task.json is the service's record."""
        self.assertEqual(machine.exported(task), machine.served(task)[0])

    def refused(self, answer, reason):
        code, body = answer
        self.assertEqual(code, 1, body)
        self.assertIn(reason, body["error"])


class TwoControllerTest(AuthorityCase):
    """Neither process takes the ledger lock, as two hosts would not, and both have read the task when they save."""

    def race(self, first, second):
        """Both commands, held before their saves; `first` is let go first. Their answers, and task.json after each."""
        held = []
        for name, argv in (("first", first), ("second", second)):
            hold = {"ready": str(self.base / (name + ".ready")), "go": str(self.base / (name + ".go"))}
            process = self.one.start(*argv, no_lock=True, hold=hold)
            held.append((process, hold))
        for process, hold in held:
            wait_for(Path(hold["ready"]), process)
        answers = []
        for process, hold in held:
            Path(hold["go"]).touch()
            answers.append((*finished(process), self.one.export(self.task).read_bytes()))
        return answers

    def setUp(self):
        super().setUp()
        self.task = self.one.running()
        self.one.remote()
        self.one.ok("pr", self.task, "--owner", A, "--url", "https://github.com/o/r/pull/1")   # A holds its lease

    def update(self, note):
        return "update", self.task, "--owner", A, "--state", "needs-user", "--note", note

    def handoff(self):
        return "handoff", self.task, "--owner", A, "--to", B, "--note", "B takes it"

    def assert_one_won(self, answers, won, lost, reason="conflict"):
        (code, body, after_first), (lost_code, lost_body, after_second) = answers
        self.assertEqual(code, 0, body)
        self.refused((lost_code, lost_body), reason)
        self.assertEqual(after_first, after_second, "the loser left task.json alone")
        self.assert_exported(self.one, self.task)
        self.assertIn(won, notes(self.one.exported(self.task)))
        self.assertNotIn(lost, notes(self.one.exported(self.task)))

    def test_of_two_updates_one_succeeds(self):
        self.assert_one_won(self.race(self.update("first"), self.update("second")), "first", "second")
        # The loser's change is not lost for good: run again, it starts from the winner's record.
        self.one.ok("reported", self.task, "--owner", A, "--note", "again")
        self.assertEqual(notes(self.one.exported(self.task))[-2:], ["first", "Reported to user: again"])

    def test_an_update_after_a_handoff_loses(self):
        self.assert_one_won(self.race(self.handoff(), self.update("late")), "Owner handoff: B takes it", "late",
                            "this task's verified controller owner")
        self.assertEqual(self.one.exported(self.task)["owner"], B)

    def test_a_handoff_after_an_update_loses(self):
        self.assert_one_won(self.race(self.update("in time"), self.handoff()), "in time", "Owner handoff: B takes it")
        self.assertEqual(self.one.exported(self.task)["owner"], A)


class CrashTest(AuthorityCase):
    """Section 3. `killed` stops an update at a point, and the next command is whatever the controller runs then."""

    def setUp(self):
        super().setUp()
        self.task = self.one.running()
        self.one.remote()

    def claimed(self):
        self.one.ok("pr", self.task, "--owner", A, "--url", "https://github.com/o/r/pull/1")

    def update(self):
        return "update", self.task, "--owner", A, "--state", "needs-user", "--note", "asked"

    def killed(self, point, *argv):
        before = self.one.export(self.task).read_bytes()
        self.assertEqual(self.one.tasks(*(argv or self.update()), kill=point), (-signal.SIGKILL, None))
        self.assertEqual(self.one.export(self.task).read_bytes(), before, "task.json is as it was")

    def recovered(self, last):
        record, _seq = self.one.served(self.task)
        self.assertEqual(self.one.exported(self.task), record)
        self.assertEqual(notes(record)[-len(last):], last)
        self.assertFalse(has_duplicates(record), notes(record))

    def test_1_before_the_commit_nothing_changed(self):
        self.claimed()
        record = self.one.served(self.task)
        self.killed("before commit")
        self.assertEqual(self.one.served(self.task), record)
        self.one.ok(*self.update())
        self.recovered(["Pull request recorded: https://github.com/o/r/pull/1", "asked"])
        self.assertEqual(self.one.sources(self.task)[-2:], ["pr", "update"])

    def test_2_after_the_commit_the_next_command_goes_on_from_it(self):
        self.claimed()
        self.killed("after commit")
        self.assertEqual(notes(self.one.served(self.task)[0])[-1], "asked")   # the service is ahead of task.json
        self.one.ok("reported", self.task, "--owner", A, "--note", "done")
        self.recovered(["asked", "Reported to user: done"])
        self.assertEqual(self.one.sources(self.task)[-2:], ["update", "reported"])

    def test_3_before_the_export_the_next_command_writes_it(self):
        """The next command may even fail: it has read the task under the lock."""
        self.claimed()
        self.killed("before export")
        self.refused(self.one.tasks("update", self.task, "--owner", A, "--state", "accepted", "--note", "no",
                                    "--evidence", "x"), "")
        self.recovered(["asked"])
        self.assertEqual(self.one.sources(self.task)[-1], "update")

    def test_4_after_the_lease_claim_the_same_epoch_is_granted_again(self):
        self.assertIsNone(self.one.epoch(A))
        self.killed("after lease")
        self.assertEqual(self.one.epoch(A), 1)
        self.one.ok(*self.update())
        self.assertEqual(self.one.epoch(A), 1)
        self.recovered(["Worker started", "asked"])
        self.assertEqual(self.one.sources(self.task)[-1], "update")

    def test_5_after_the_lineage_line_the_same_command_goes_on_from_it(self):
        """`new` writes its lineage line, then the task. On files the same command is then refused, as it always was: a
        line without a task is a lost history. The service can say that there never was one."""
        for backend, machine in (("files", Machine(self.base / "files", backend="files")), ("remote", self.one)):
            argv = machine.new_arguments()
            self.assertEqual(machine.tasks(*argv, kill="before save"), (-signal.SIGKILL, None))
            if backend == "files":
                self.refused(machine.tasks(*argv), "lineage index exists but task history is missing")
        task = self.one.ok(*argv)["task"]["id"]
        self.assertEqual(self.one.served(task)[0], self.one.exported(task))
        self.assertEqual(set(self.one.sources(task)), {"new"})
        self.assertEqual(self.one.lineage(task), [[["member", task, None]], True, False])

    def test_a_lost_answer_is_asked_for_again_within_the_command(self):
        """Point 2 without the kill: the request is sent again and the history has one line."""
        self.claimed()
        self.one.log.unlink()
        self.one.ok(*self.update(), lose=True)
        self.assertEqual(self.one.requests().count("submit"), 2)
        self.recovered(["Pull request recorded: https://github.com/o/r/pull/1", "asked"])
        self.assertEqual(self.one.sources(self.task)[-2:], ["pr", "update"])

    def test_a_refused_save_leaves_the_worker_its_credentials(self):
        """tasks.py removes an ended attempt's credential file. Before the commit the attempt has not ended."""
        creds = self.one.client_state / "creds"
        creds.mkdir(parents=True, exist_ok=True, mode=0o700)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import aws_creds\n"
                "print(aws_creds.attempt_creds_path(sys.argv[2], sys.argv[3], 1))")
        path = Path(subprocess.run([sys.executable, "-c", code, str(HERE), str(self.one.client_state), self.task],
                                   capture_output=True, text=True, check=True, env=self.one.env).stdout.strip())
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text("{}")
        path.chmod(0o600)
        self.one.use("dual")
        edit = ("import json, sys; sys.path.insert(0, sys.argv[1]); import tasks\n"
                "task = tasks.read_task(sys.argv[2], sys.argv[3])\n"
                "task['attempts'][-1]['ledger'] = {'mode': 'work', 'creds': sys.argv[4], 'state': sys.argv[5]}\n"
                "tasks.COMMAND['name'] = 'bind'; tasks.save_task(tasks.Path(sys.argv[2]), task)")
        subprocess.run([sys.executable, "-c", edit, str(HERE), str(self.one.root), self.task, str(path),
                        str(self.one.client_state)], check=True, env=self.one.env)
        self.one.remote()
        ending = ("update", self.task, "--owner", A, "--state", "cancelled", "--note", "Owner withdrew")
        self.killed("before commit", *ending)
        self.assertTrue(path.exists(), "the worker still runs")
        self.one.ok(*ending)
        self.assertFalse(path.exists())
        self.assertTrue(self.one.served(self.task)[0]["attempts"][-1]["ledger"]["creds_removed"])
        self.assert_exported(self.one, self.task)


class UnsavedTest(AuthorityCase):
    """`new` and `attempt` write a line to the lineage index on this host, then save the task. When the save fails, the
    line stays; the same command, run again once the cause is gone, takes it over and adds none."""

    SECRET = "AKIA" + "Z" * 16   # only shaped like a key

    def setUp(self):
        super().setUp()
        self.one.remote()
        self.one.new()   # A holds its lease

    def saved(self, argv, predecessors=()):
        task = self.one.ok(*argv)["task"]["id"]
        self.assert_exported(self.one, task)
        members = [["member", name, None] for name in (*predecessors, task)]
        self.assertEqual(self.one.lineage(task), [members, True, False])
        return task

    def test_new_succeeds_after_an_outage(self):
        argv = self.one.new_arguments()
        self.one.down.write_text("503")
        self.refused(self.one.tasks(*argv), "unavailable")   # the first read already fails: nothing was written
        self.one.down.unlink()
        for _ in range(2):
            self.refused(self.one.tasks(*argv, down="submit"), "unavailable")
        self.saved(argv)

    def test_new_succeeds_with_a_corrected_scope_after_a_refused_record(self):
        argv = self.one.new_arguments()
        scope = argv.index("--scope") + 1
        code, answer = self.one.tasks(*argv[:scope], "Use " + self.SECRET, *argv[scope + 1:])
        self.refused((code, answer), "secret")
        self.assertNotIn(self.SECRET, json.dumps(answer))
        task = self.saved([*argv[:scope], "Use the key of the host", *argv[scope + 1:]])
        self.assertEqual(self.one.served(task)[0]["scope"], "Use the key of the host")

    def test_new_succeeds_after_the_lease_was_taken_back(self):
        argv, two = self.one.new_arguments(), self.other_host()
        self.assertEqual(two.takeover("--via-service", "--claim-lease", "--to", A)[0], 0)
        self.refused(self.one.tasks(*argv), "lease_superseded")
        self.assertEqual(self.one.takeover("--via-service", "--claim-lease", "--to", A)[0], 0)
        self.saved(argv)

    def test_a_second_task_of_the_request_succeeds_too(self):
        argv = self.one.new_arguments()
        first = self.saved(argv)
        self.refused(self.one.tasks(*argv, down="submit"), "unavailable")
        self.saved(argv, [first])

    def test_a_line_that_shows_work_of_a_missing_task_still_refuses(self):
        """Only a creation can be taken over. A reservation says that the task was saved once."""
        argv = self.one.new_arguments()
        self.refused(self.one.tasks(*argv, down="submit"), "unavailable")
        self.one.python(
            "path = max((Path(sys.argv[2]) / '.quota-lineage').glob('*.jsonl'),\n"
            "           key=lambda item: item.stat().st_mtime_ns)\n"
            "member = json.loads(path.read_text())['event']\n"
            "tasks.append_lineage_index(Path(sys.argv[2]), member, {'kind': 'reserve', 'task_id': member['task_id'],\n"
            "                                                      'attempt': 1})\nprint('null')", str(self.one.root))
        self.refused(self.one.tasks(*argv), "lineage index exists but task history is missing")

    def test_an_attempt_succeeds_after_an_outage(self):
        task = self.one.new()
        argv = ("attempt", task, "--owner", A, "--profile", "dev", "--kind", "codex", "--model", "default", "--reason",
                "Task fit", "--route", "herdr1")
        self.refused(self.one.tasks(*argv, down="submit"), "unavailable")
        self.one.ok(*argv)
        self.assert_exported(self.one, task)
        [attempt] = self.one.served(task)[0]["attempts"]
        lines, head, _incomplete = self.one.lineage(task)   # a legacy attempt never counts as complete
        self.assertEqual((lines, head), ([["member", task, None], ["reserve", task, attempt["nonce"]]], True))

    def _auto_new_arguments(self, *extra):
        argv = self.one.new_arguments(*extra)
        argv[argv.index("--contract") + 1] = "envelope-v1"
        policy = argv.index("--quota-policy")
        argv[policy + 1] = "auto-v1"
        reason = argv.index("--legacy-reason")
        del argv[reason:reason + 2]
        return argv

    def test_last_budgeted_attempt_succeeds_after_an_outage(self):
        task = self.one.new("--max-attempts", "1")
        argv = ("attempt", task, "--owner", A, "--profile", "dev", "--kind", "codex", "--model", "default", "--reason",
                "Task fit", "--route", "herdr1")
        self.refused(self.one.tasks(*argv, down="submit"), "unavailable")
        before_lines, _head, _incomplete = self.one.lineage(task)
        self.assertEqual([row[:2] for row in before_lines], [["member", task], ["reserve", task]])
        reserved_nonce = before_lines[1][2]
        self.one.ok(*argv)
        self.assert_exported(self.one, task)
        [attempt] = self.one.served(task)[0]["attempts"]
        self.assertEqual(attempt["nonce"], reserved_nonce)
        lines, head, _incomplete = self.one.lineage(task)
        self.assertEqual((lines, head), ([["member", task, None], ["reserve", task, reserved_nonce]], True))

        # A second task in the same lineage cannot reuse budget already spent by the first task.
        shared = self.one.new_arguments("--max-attempts", "1")
        first = self.one.ok(*shared)["task"]["id"]
        self.one.ok("attempt", first, "--owner", A, "--profile", "dev", "--kind", "codex", "--model", "default",
                    "--reason", "Task fit", "--route", "herdr1")
        second = self.one.ok(*shared)["task"]["id"]
        self.refused(self.one.tasks("attempt", second, "--owner", A, "--profile", "dev", "--kind", "codex",
                                    "--model", "default", "--reason", "Task fit", "--route", "herdr1"),
                     "attempt budget exhausted")

        # Once a reservation progressed past reserve, it is no longer an unsaved reserve and stays blocked.
        progressed = self.one.new("--max-attempts", "1")
        progressed_argv = ("attempt", progressed, "--owner", A, "--profile", "dev", "--kind", "codex",
                           "--model", "default", "--reason", "Task fit", "--route", "herdr1")
        self.refused(self.one.tasks(*progressed_argv, down="submit"), "unavailable")
        progressed_nonce = self.one.lineage(progressed)[0][1][2]
        self.one.python(
            "root = Path(sys.argv[2]); task = tasks.read_task(root, sys.argv[3])\n"
            "tasks.append_lineage_index(root, task['origin'], {'kind': 'allocation_intent', 'task_id': task['id'],\n"
            "    'attempt': 1, 'nonce': sys.argv[4], 'allocation_id': 'a' * 32})\nprint('null')",
            str(self.one.root), progressed, progressed_nonce)
        self.refused(self.one.tasks(*progressed_argv), "attempt budget exhausted")

        # On a files backend there is no authoritative service to prove a reserve was never saved.
        files = Machine(self.base / "files-budget", backend="files")
        ftask = files.new("--max-attempts", "1")
        files.python(
            "root = Path(sys.argv[2]); task = tasks.read_task(root, sys.argv[3])\n"
            "tasks.append_lineage_index(root, task['origin'], {'kind': 'reserve', 'task_id': task['id'],\n"
            "    'attempt': 1, 'nonce': '1' * 16})\nprint('null')",
            str(files.root), ftask)
        self.refused(files.tasks("attempt", ftask, "--owner", A, "--profile", "dev", "--kind", "codex",
                                 "--model", "default", "--reason", "Task fit", "--route", "herdr1"),
                     "attempt budget exhausted")

    def test_selection_inputs_allows_last_budgeted_unsaved_reserve_only(self):
        shared = self._auto_new_arguments("--max-attempts", "1")
        task = self.one.ok(*shared)["task"]["id"]
        sibling = self.one.ok(*shared)["task"]["id"]
        self.one.python(
            "root = Path(sys.argv[2]); task = tasks.read_task(root, sys.argv[3])\n"
            "tasks.append_lineage_index(root, task['origin'], {'kind': 'reserve', 'task_id': task['id'],\n"
            "    'attempt': 1, 'nonce': '2' * 16})\nprint('null')",
            str(self.one.root), task)

        probe = (
            "import hashlib, quota\nfrom unittest import mock\n"
            "root = Path(sys.argv[2]); task = tasks.read_task(root, sys.argv[3])\n"
            "allow_reserved = sys.argv[4] == '1'\n"
            "exe = root / 'fake-claude'\nexe.write_bytes(b'x'); exe.chmod(0o700)\n"
            "plan = root / task['id'] / 'plan-claude.json'\n"
            "plan.write_text(json.dumps({'harness': 'claude', 'model': 'haiku', 'effort': 'medium',\n"
            "    'profile': 'dev', 'route': 'hc', 'native_executable': str(exe),\n"
            "    'native_executable_stat': quota.executable_stat(exe)}))\n"
            "doc = {'schema': 'quota-selection-request-v1', 'task_id': task['id'],\n"
            "    'owner_epoch': tasks.placement.owner_epoch(task),\n"
            "    'origin_receipt_sha256': task['origin']['receipt_sha256'],\n"
            "    'work_type': 'Small edits, extraction', 'stage': None, 'review_author': None,\n"
            "    'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev',\n"
            "    'route': 'hc', 'allowed_harnesses': ['claude'], 'required_tools': [],\n"
            "    'plans': {'claude': {'path': str(plan), 'sha256': hashlib.sha256(plan.read_bytes()).hexdigest()}}}\n"
            "with mock.patch.object(tasks.placement, 'verify_claude_plan', return_value=True, create=True), \\\n"
            "     mock.patch.object(tasks.shutil, 'which', return_value=str(exe)):\n"
            "    try:\n"
            "        out = tasks.selection_inputs(root, task, doc, 1_760_000_000, allow_reserved=allow_reserved)\n"
            "        print(json.dumps({'ok': True, 'selected': out['decision']['outcome']['selected']}))\n"
            "    except ValueError as error:\n"
            "        print(json.dumps({'ok': False, 'error': str(error)}))\n"
        )
        # Task owning the unsaved reserve for attempt 1 passes selection_inputs with allow_reserved=False.
        self.assertEqual(self.one.python(probe, str(self.one.root), task, "0"), {"ok": True, "selected": "claude"})
        # Sibling task in the same lineage does not own that reserve and is still refused.
        refused = self.one.python(probe, str(self.one.root), sibling, "0")
        self.assertFalse(refused["ok"])
        self.assertIn("attempt budget exhausted", refused["error"])
        # Once the reserve progresses to allocation_intent, selection_inputs refuses the owning task too.
        self.one.python(
            "root = Path(sys.argv[2]); task = tasks.read_task(root, sys.argv[3])\n"
            "tasks.append_lineage_index(root, task['origin'], {'kind': 'allocation_intent', 'task_id': task['id'],\n"
            "    'attempt': 1, 'nonce': '2' * 16, 'allocation_id': 'b' * 32})\nprint('null')",
            str(self.one.root), task)
        progressed = self.one.python(probe, str(self.one.root), task, "0")
        self.assertFalse(progressed["ok"])
        self.assertIn("attempt budget exhausted", progressed["error"])


class LeaseTest(AuthorityCase):
    def setUp(self):
        super().setUp()
        self.task = self.one.running()
        self.one.remote()

    def note(self, machine, text, owner=A, task=None):
        return machine.tasks("reported", task or self.task, "--owner", owner, "--note", text)

    def assert_locked_out(self, machine, owner=A, task=None):
        """Two commands of owner fail, and neither asks for the lease or changes a thing."""
        task = task or self.task
        before = machine.export(task).read_bytes(), machine.leases(), machine.epoch(owner), machine.served(task)
        machine.log.unlink(missing_ok=True)
        for text in ("late", "later"):
            self.refused(self.note(machine, text, owner, task), "lease_superseded")
        self.assertNotIn("lease", machine.requests())
        self.assertIn("submit", machine.requests())   # the control: the save itself was tried
        self.assertEqual((machine.export(task).read_bytes(), machine.leases(), machine.epoch(owner),
                          machine.served(task)), before)

    def test_a_controller_whose_lease_another_host_took_is_refused_until_it_claims_it(self):
        self.assertEqual(self.note(self.one, "mine")[0], 0)
        two = self.other_host()
        code, claimed = two.takeover("--via-service", "--claim-lease", "--to", A)
        self.assertEqual((code, claimed.get("epoch")), (0, 2), claimed)
        self.assertEqual(self.note(two, "theirs")[0], 0)
        self.one.tasks("show", self.task)
        self.assertEqual(notes(self.one.served(self.task)[0])[-1], "Reported to user: theirs")
        self.refused(self.note(self.one, "late"), "lease_superseded")   # this one brings the export up to date
        self.assert_locked_out(self.one)
        # Asked to, it takes the lease back, and then the other host is the one refused.
        code, claimed = self.one.takeover("--via-service", "--claim-lease", "--to", A)
        self.assertEqual((code, claimed.get("epoch")), (0, 3), claimed)
        self.assertEqual(self.note(self.one, "mine again")[0], 0)
        self.assert_exported(self.one, self.task)
        self.refused(self.note(two, "late"), "lease_superseded")

    def test_a_takeover_moves_the_tasks_and_fences_the_old_owner(self):
        kept = self.one.new()
        self.one.ok("update", kept, "--owner", A, "--state", "cancelled", "--note", "Owner withdrew")
        code, moved = self.one.as_(B).takeover("--from", A, "--to", B, "--note", "B stands in")
        self.assertEqual((code, moved.get("moved")), (0, 1), moved)
        self.assertEqual(self.one.exported(self.task)["owner"], B)
        self.assert_exported(self.one, self.task)
        self.assertEqual(self.one.sources(self.task)[-1], "handoff")
        # What A still owns it cannot change any more either: its commands are late ones.
        self.assert_locked_out(self.one, A, kept)
        self.assertNotEqual(self.note(self.one, "late")[0], 0)
        self.assertEqual(self.note(self.one, "mine now", B)[0], 0)
        # A takes the work back, which is an explicit act of A and gives it its lease again.
        code, moved = self.one.as_(A).takeover("--from", B, "--to", A, "--note", "A is back")
        self.assertEqual((code, moved.get("moved")), (0, 1), moved)
        self.assertEqual(self.note(self.one, "mine again")[0], 0)
        self.assertEqual(self.note(self.one, "and this", A, kept)[0], 0)
        self.assert_exported(self.one, self.task)

    def test_a_task_goes_to_a_controller_that_never_had_a_lease(self):
        self.one.ok("handoff", self.task, "--owner", A, "--to", B, "--note", "B takes it")
        self.assertEqual(self.one.served(self.task)[0]["owner"], B)
        self.assertEqual(self.note(self.one, "mine now", B)[0], 0)
        self.assertEqual(self.note(self.one, "late")[0], 1)
        self.assertEqual(self.one.epoch(B), 1)

    def test_a_push_through_the_service_is_exported_here_too(self):
        """takeover.py --via-service, which a cross-host move will use, on a host whose ledger is the service's."""
        self.one.settings["cross_host"] = True
        self.one.remote()
        code, claimed = self.one.as_(B).takeover("--via-service", "--claim-lease", "--to", B)
        self.assertEqual((code, claimed.get("epoch")), (0, 1), claimed)
        code, moved = self.one.as_(A).takeover("--via-service", "--from", A, "--to", B, "--note", "B stands in")
        self.assertEqual((code, moved.get("moved")), (0, 1), moved)
        self.assertEqual(self.one.exported(self.task)["owner"], B)
        self.assert_exported(self.one, self.task)
        self.assertEqual(self.note(self.one, "mine now", B)[0], 0)
        # The pusher's own lease is the one it holds here, so it goes on with its other tasks.
        other = self.one.new()
        self.assertEqual(self.one.served(other)[0]["owner"], A)

    def test_a_takeover_of_nothing_takes_no_lease(self):
        self.one.ok("update", self.task, "--owner", A, "--state", "cancelled", "--note", "Owner withdrew")
        self.assertEqual(self.note(self.one, "cancelled")[0], 0)
        for argv in (("--dry-run",), ()):
            code, moved = self.one.as_(B).takeover("--from", A, "--to", B, "--note", "B stands in", *argv)
            self.assertEqual((code, moved.get("moved")), (0, 0), moved)
        self.assertEqual((self.one.epoch(A), self.one.epoch(B)), (1, None))


class DispatchTest(AuthorityCase):
    def reserved(self):
        task = self.one.new("--workspace-mode", "repository_read")
        plan = self.one.base / "plan.json"
        plan.write_text(json.dumps({"route": "herdr1", "harness": "codex", "profile": "dev", "launch_ready": True,
                                    "argv": ["codex", "--no-daemon", "-m", "model", "-c", "model_reasoning_effort=low"],
                                    "env_set": {}, "env_unset": []}))
        self.one.ok("attempt", task, "--owner", A, "--kind", "codex", "--model", "model", "--effort", "low",
                    "--profile", "dev", "--route", "herdr1", "--plan", str(plan), "--reason", "fixture")
        self.one.remote()
        return task

    def open(self, task, **ask):
        """worker-open against a fake terminal server: (exit code, answer, the calls that created something)."""
        world = self.one.base / "world.jsonl"
        code, answer = self.one.tasks("worker-open", task, "--owner", A, "--herdr-session", "fixture",
                                      world=str(world), **ask)
        calls = [json.loads(line) for line in world.read_text().splitlines()]
        return code, answer, [argv for argv in calls if "create" in argv]

    def test_dispatch_rechecks_the_service_not_the_export(self):
        task = self.reserved()
        two = self.other_host()
        intrude = ["/usr/bin/env", "-i", *(f"{name}={value}" for name, value in two.env.items()), sys.executable,
                   "-c", HAND_OVER, str(HERE), str(two.root), task, B, str(self.one.export(task))]
        code, answer, created = self.open(task, intrude=intrude)
        self.assertEqual(self.one.served(task)[0]["owner"], B)      # it was handed over while the command ran
        self.assertEqual(created, [], "nothing is created for a task that is no longer this controller's")
        self.refused((code, answer), "dispatch owner or epoch changed")

    def test_a_worker_is_opened_when_the_service_agrees(self):
        """The control: the same command without the other host creates the space and the tab."""
        task = self.reserved()
        code, answer, created = self.open(task)
        self.assertEqual(code, 0, answer)
        self.assertTrue(created)
        self.assert_exported(self.one, task)


class ReadTest(AuthorityCase):
    def setUp(self):
        super().setUp()
        self.task = self.one.running()
        self.one.remote()
        self.behind()

    def behind(self):
        """The service has a line that the export lacks: the process was killed between the two."""
        self.assertEqual(self.one.tasks("update", self.task, "--owner", A, "--state", "needs-user", "--note", "asked",
                                        kill="after commit")[0], -signal.SIGKILL)
        self.assertEqual(self.one.exported(self.task)["state"], "running")

    def test_list_and_prs_answer_from_the_service(self):
        listed = self.one.ok("list", "--owner", A)
        self.assertEqual([(task["id"], task["state"]) for task in listed["tasks"]], [(self.task, "needs-user")])
        self.assertNotIn("stale", listed)
        self.assertEqual(self.one.ok("show", self.task)["task"]["state"], "needs-user")

    def test_a_list_without_the_service_says_so_and_a_write_fails(self):
        self.one.down.write_text("503")
        before = self.one.export(self.task).read_bytes()
        listed = self.one.ok("list", "--owner", A)
        self.assertEqual([(task["id"], task["state"]) for task in listed["tasks"]], [(self.task, "running")])
        self.assertIs(listed.get("stale"), True, listed.keys())
        self.assertIn("unavailable", listed["stale_reason"])
        for argv in (("show", self.task), ("reported", self.task, "--owner", A, "--note", "no")):
            with self.subTest(argv[0]):
                self.refused(self.one.tasks(*argv), "unavailable")
        self.assertEqual(self.one.export(self.task).read_bytes(), before)

    def test_a_takeover_never_moves_what_a_stale_list_names(self):
        self.one.down.write_text("503")
        self.refused(self.one.as_(B).takeover("--from", A, "--to", B, "--note", "B stands in"), "stale")

    def board(self):
        ruby = shutil.which("ruby")
        if ruby is None:
            self.skipTest("no ruby")
        done = subprocess.run([ruby, str(HERE / "board.rb"), "--dump-json", "--no-gh", "--state-dir",
                               str(self.one.root)], env={**os.environ, **self.one.env, "HOME": os.environ["HOME"]},
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_board_shows_the_service_and_marks_the_exports_as_stale(self):
        def states(board):
            return [card["state"] for section in json_lists(board) for card in section
                    if isinstance(card, dict) and card.get("id") == self.task and "state" in card]
        board = self.board()
        self.assertIn("needs-user", states(board))
        self.assertNotIn("stale", board)
        self.one.down.write_text("503")
        board = self.board()
        self.assertIn("running", states(board))
        self.assertIn("unavailable", board.get("stale") or "")

    def test_prune_goes_by_the_service_and_removes_nothing_without_it(self):
        """The export says running, the service says cancelled: the local clone may go, the record stays."""
        self.one.ok("update", self.task, "--owner", A, "--state", "running", "--note", "answered", "--evidence", "x")
        self.assertEqual(self.one.tasks("update", self.task, "--owner", A, "--state", "cancelled", "--note",
                                        "Owner withdrew", kill="after commit")[0], -signal.SIGKILL)
        self.assertEqual(self.one.exported(self.task)["state"], "running")
        origin, clone = self.base / "origin.git", self.one.root / self.task / "attempt-1" / "repo"
        git = {**self.one.env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               **{f"GIT_{who}_{what}": "t@sample.example" for who in ("AUTHOR", "COMMITTER")
                  for what in ("NAME", "EMAIL")}}
        for argv in (["init", "-q", "--bare", str(origin)], ["clone", "-q", str(origin), str(clone)],
                     ["-C", str(clone), "commit", "-q", "--allow-empty", "-m", "seed"],
                     ["-C", str(clone), "push", "-q", "origin", "HEAD"]):
            subprocess.run(["git", *argv], env=git, check=True, capture_output=True)
        self.one.down.write_text("503")
        code, answer = self.one.script("prune.py", self.task, "--apply")
        self.assertNotEqual(code, 0, answer)
        self.assertTrue(clone.exists())
        self.one.down.unlink()
        code, answer = self.one.script("prune.py", self.task, "--apply")
        self.assertEqual((code, answer.get("deleted")), (0, 1), answer)
        self.assertFalse(clone.exists())
        self.assert_exported(self.one, self.task)
        self.assertEqual(self.one.exported(self.task)["state"], "cancelled")

    def test_a_worker_is_found_on_a_files_ledger_with_a_broken_client_config(self):
        """As before M9: on files the worker's record is its task.json, whatever the client config says."""
        one = Machine(self.base / "files", backend="files")
        task = one.new()
        root = one.home / ".local" / "state" / "ledger"
        root.parent.mkdir(parents=True)
        shutil.copytree(one.root, root)
        code = ("found = tasks.worker_ledger_record({'argv': ['env', 'COS_WORKER_TASK_ID=' + sys.argv[3],\n"
                "                                             'COS_STATE_DIR=' + sys.argv[2], 'claude']})\n"
                "print(json.dumps(found and found['task']['id']))")
        self.assertEqual(one.python(code, str(root), task), task)
        for broken in ("{", "[]", json.dumps({**one.settings, "boundary": "nobody"})):
            one.config.write_text(broken)
            with self.subTest(broken[:20]):
                self.assertEqual(one.python(code, str(root), task), task)

    def test_prune_leaves_a_task_that_the_service_does_not_have(self):
        lost = self.one.root / ("f" * 16)
        (lost / "attempt-1").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(lost / "attempt-1" / "repo")], check=True)
        (lost / "task.json").write_text(json.dumps({"id": lost.name, "owner": A, "state": "accepted", "history": [
            {"at": "2026-01-01T00:00:00+00:00", "state": "accepted", "note": "old"}]}))
        code, answer = self.one.script("prune.py", "--terminal", "--apply")
        self.assertEqual((code, answer.get("deleted")), (0, 0), answer)
        self.assertTrue((lost / "attempt-1" / "repo").exists())


def json_lists(value):
    """Every list inside value."""
    if isinstance(value, list):
        yield value
        for item in value:
            yield from json_lists(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from json_lists(item)


SUITE = '''
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "state"
        (self.root / ("a" * 16)).mkdir(parents=True)
        self.path = self.root / ("a" * 16) / "task.json"
        self.path.write_text(json.dumps({"id": "a" * 16, "owner": "O#1", "topic": "t", "state": "queued",
            "attempts": [], "history": [{"at": "2026-12-20T00:00:00+00:00", "state": "queued", "note": "Task created",
            "evidence": []}], "report_pending": False, "created_at": "2026-12-20T00:00:00+00:00",
            "updated_at": "2026-12-20T00:00:00+00:00"}))
    def test_command(self):
        done = subprocess.run([sys.executable, %(tasks)r, "update", "a" * 16, "--state", "cancelled", "--note", "n"],
                              env={**os.environ, "COS_STATE_DIR": str(self.root)}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.path.read_text())["state"], "cancelled")
    def test_backend(self):
        import ledger_store
        self.assertEqual(getattr(ledger_store.open(self.root), "backend", "files"), "files")
'''


# A suite whose tests name another home, as test_linear does, and start a process.
HOMELESS = """
import os, subprocess, sys, tempfile, unittest
from unittest import mock

ASK = [sys.executable, "-c", "import os; print(os.environ.get('COS_LEDGER_CONFIG'))"]

class Fixture(unittest.TestCase):
    def test_inherited(self):
        self.assertIsNone(os.environ.get("COS_STATE_DIR"))
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, HOME=home):
            self.assertEqual(subprocess.run(ASK, capture_output=True, text=True).stdout, "None\\n")

    def test_named(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, HOME=home, COS_STATE_DIR=%(live)r):
            self.assertEqual(subprocess.run(ASK, capture_output=True, text=True).stdout, "None\\n")
"""


# A suite whose test opens its ledger and starts processes from many threads, as test_inbox does.
THREADS = """
import os, subprocess, sys, tempfile, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import ledger_store

ASK = [sys.executable, "-c", "import os; print(os.environ.get('COS_LEDGER_CONFIG') is not None)"]

class Fixture(unittest.TestCase):
    def test_threads(self):
        with tempfile.TemporaryDirectory() as root:
            def one(index):
                if index % 4:
                    return ledger_store.open(Path(root)).backend
                return subprocess.run(ASK, env={**os.environ, "COS_STATE_DIR": root}, capture_output=True,
                                      text=True).stdout.strip()
            with ThreadPoolExecutor(12) as pool:
                self.assertEqual(set(pool.map(one, range(400))), {"remote", "True"})
        self.assertIsNone(os.environ.get("COS_LEDGER_CONFIG"))
"""


class SuitesTest(unittest.TestCase):
    """m9_suites.py over a directory with one suite, whose test_backend passes on files only."""

    def setUp(self):
        os.umask(0o077)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.suites = self.base / "suites"
        self.suites.mkdir()
        (self.suites / "test_fixture.py").write_text(SUITE % {"tasks": str(HERE / "tasks.py")})
        self.exempt = self.base / "exempt.json"
        self.exempt.write_text("[]")

    def run_suites(self, backend, **env):
        out = self.base / ("out-" + backend)
        done = subprocess.run([sys.executable, str(HERE / "m9_suites.py"), "--backend", backend, "--out", str(out),
                               "--suites", str(self.suites), "--exemptions", str(self.exempt)],
                              capture_output=True, text=True, timeout=120, env={**os.environ, **env})
        try:
            return done.returncode, json.loads(done.stdout), out
        except ValueError:
            return done.returncode, done.stderr, out

    def test_the_summary_has_the_contract_s_keys_and_a_failure_fails_the_run(self):
        code, answer, _out = self.run_suites("files")
        self.assertEqual((code, answer), (0, {"backend": "files", "modules": 1, "passed": 2, "failed": [],
                                              "exempt": []}))
        code, answer, out = self.run_suites("remote-inproc")
        self.assertEqual(code, 1, answer)
        self.assertEqual((answer["passed"], answer["failed"]), (1, ["test_fixture.Fixture.test_backend"]))
        # The control that the suite really ran over the service: its requests were counted.
        counted = json.loads((out / "test_fixture.json").read_text())["service"]
        self.assertGreater(counted["saves"], 0, counted)

    def test_the_runner_s_own_ledger_is_never_converted(self):
        """A terminal of this skill exports COS_STATE_DIR, the live ledger. A test that names another home and starts
        a process must not have that ledger read into a service."""
        home = self.base / "home"
        live = home / ".local" / "state" / "chief-of-staff"
        (live / ("a" * 16)).mkdir(parents=True, mode=0o700)
        (live / ("a" * 16) / "task.json").write_text(json.dumps(
            {"id": "a" * 16, "owner": A, "topic": "live", "state": "queued", "attempts": [], "history": []}))
        (self.suites / "test_fixture.py").write_text(HOMELESS % {"live": str(live)})
        code, answer, out = self.run_suites("remote-inproc", HOME=str(home), COS_STATE_DIR=str(live))
        self.assertEqual((code, answer), (0, {"backend": "remote-inproc", "modules": 1, "passed": 2, "failed": [],
                                              "exempt": []}), (out / "test_fixture.txt").read_text())
        counted = json.loads((out / "test_fixture.json").read_text())["service"]
        self.assertEqual((counted["roots"], counted["registered"]), (0, 0), counted)

    def test_threads_of_a_test_open_one_ledger_and_leave_the_environment_alone(self):
        (self.suites / "test_fixture.py").write_text(THREADS)
        for _ in range(2):
            code, answer, out = self.run_suites("remote-inproc")
            self.assertEqual((code, answer["passed"], answer["failed"]), (0, 1, []),
                             (out / "test_fixture.txt").read_text())

    def test_an_exemption_needs_a_reason_and_still_runs_on_files(self):
        name = "test_fixture.Fixture.test_backend"
        self.exempt.write_text(json.dumps([{"test": name, "reason": "asserts the files backend"}]))
        code, answer, _out = self.run_suites("remote-inproc")
        self.assertEqual((code, answer["passed"], answer["failed"]), (0, 1, []), answer)
        self.assertEqual(answer["exempt"], [{"test": name, "reason": "asserts the files backend"}])
        code, answer, _out = self.run_suites("files")
        self.assertEqual((code, answer["passed"], answer["exempt"]), (0, 2, []), answer)
        for entries in ([{"test": name, "reason": " "}], [{"test": name}],
                        [{"test": "test_fixture.Fixture.test_gone", "reason": "there is no such test"}]):
            with self.subTest(entries):
                self.exempt.write_text(json.dumps(entries))
                self.assertNotEqual(self.run_suites("remote-inproc")[0], 0)


if __name__ == "__main__":
    unittest.main()
