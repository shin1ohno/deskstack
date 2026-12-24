#!/usr/bin/env python3
"""Start-up of tasks.py: the thin entry over tasks_impl.py, for every way the scripts load it.

Each case runs in a fresh interpreter on a private copy of the scripts without __pycache__, as after a deploy."""
import contextlib
import fcntl
import functools
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
OWNER = "fixture#controller"
TASK = "0123456789abcdef"

# How each script gets hold of tasks.py. Every snippet leaves `found`: the TASK_ID pattern, or the module.
MODULE_LOADERS = {
    "inbox.py": "import inbox; found = inbox.task_id_pattern()",
    "watch.py": "import watch; found = watch.ledger_module()",
    "pr_gate.py": "import pr_gate; found = pr_gate.tasks_module()",
    "ledger_conservation.py": "import ledger_conservation; found = ledger_conservation.load_tasks_module()",
    "placement.py": """
import placement, tasks
class Seen(Exception): pass
def seen(*args, **options): raise Seen
tasks.verify_current_selection = seen      # placement's own `import tasks` must reach this module
try: placement.verify_auto_dispatch(None, {}, {}, None)
except Seen: found = tasks
""",
}
# These two run tasks.py as a command.
COMMAND_LOADERS = {
    "reconcile-scan.py": """
import importlib.util
spec = importlib.util.spec_from_file_location("reconcile_scan", "reconcile-scan.py")
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
answer = module.run_json("prs", "--owner", "fixture#controller")
""",
    "takeover.py": "import takeover; answer = takeover.ledger(60, 'prs', '--owner', 'fixture#controller')",
}


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class Scripts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.scripts, self.root = self.base / "scripts", self.base / "state"
        self.scripts.mkdir()
        self.root.mkdir(mode=0o700)
        for path in SCRIPTS.iterdir():
            if path.is_file() and not path.name.startswith("test_"):
                shutil.copy2(path, self.scripts / path.name)
        shutil.copytree(SCRIPTS / "tomli", self.scripts / "tomli", ignore=shutil.ignore_patterns("__pycache__"))
        self.env = {key: value for key, value in os.environ.items() if not key.startswith(("COS_", "PYTHON"))}
        self.env.update(COS_STATE_DIR=str(self.root), COS_LEDGER_CONFIG=str(self.base / "no-config.json"),
                        COS_LEDGER_STATE=str(self.base / "client-state"))

    def python(self, *argv, **options):
        return subprocess.run([sys.executable, *argv], cwd=self.scripts, env=self.env, capture_output=True, text=True,
                              timeout=60, **options)

    def snippet(self, text):
        done = self.python("-c", text)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def bytecode(self):
        return sorted((self.scripts / "__pycache__").glob("tasks_impl.*.pyc"))


class EntryTest(Scripts):
    def test_module_loaders_get_the_program_and_cache_its_bytecode(self):
        report = """
import json, re
pattern = found if isinstance(found, re.Pattern) else found.TASK_ID
print(json.dumps({"pattern": pattern.pattern,
                  "program": None if found is pattern else found.run.__code__.co_filename.rsplit("/", 1)[1]}))
"""
        for script, load in MODULE_LOADERS.items():
            with self.subTest(script=script):
                shutil.rmtree(self.scripts / "__pycache__", ignore_errors=True)
                answer = self.snippet(load + report)
                self.assertEqual(answer["pattern"], "[a-f0-9]{16}")
                self.assertIn(answer["program"], (None, "tasks_impl.py"))
                self.assertEqual(len(self.bytecode()), 1, "the program's bytecode was not cached")

    def test_command_loaders_run_the_program_and_cache_its_bytecode(self):
        for script, load in COMMAND_LOADERS.items():
            with self.subTest(script=script):
                shutil.rmtree(self.scripts / "__pycache__", ignore_errors=True)
                self.assertEqual(self.snippet(load + "\nimport json; print(json.dumps(answer))"), {"prs": []})
                self.assertEqual(len(self.bytecode()), 1, "the program's bytecode was not cached")

    def test_a_second_command_reuses_the_bytecode_and_an_edit_replaces_it(self):
        command = ("tasks.py", "prs", "--owner", OWNER)
        self.assertEqual(json.loads(self.python(*command).stdout), {"prs": []})
        first = self.bytecode()[0].stat()
        self.assertEqual(json.loads(self.python(*command).stdout), {"prs": []})
        self.assertEqual(self.bytecode()[0].stat().st_ino, first.st_ino, "the program was compiled again")
        program = self.scripts / "tasks_impl.py"
        text = program.read_text()
        self.assertEqual(text.count('return {"prs": '), 1)
        program.write_text(text.replace('return {"prs": ', 'return {"edited": '))
        self.assertEqual(json.loads(self.python(*command).stdout), {"edited": []})

    def test_the_entry_owns_the_programs_names_and_every_load_is_its_own_instance(self):
        answer = self.snippet("""
import importlib.util, json, sys
import tasks
def load(name):
    spec = importlib.util.spec_from_file_location(name, "tasks.py")
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module
one, two = load("one"), load("two")
one.now = lambda: "patched"
record = lambda: {"state": "queued", "history": []}
a, b = record(), record()
one.event(a, "x"); two.event(b, "x")
print(json.dumps({"patched": a["updated_at"], "other": b["updated_at"] == "patched", "name": tasks.run.__module__,
                  "file": one.__file__.rsplit("/", 1)[-1], "apart": one.COMMAND is not two.COMMAND,
                  "impl_imported": "tasks_impl" in sys.modules, "program": one.run.__code__.co_filename.rsplit("/", 1)[1]}))
""")
        self.assertEqual(answer, {"patched": "patched", "other": False, "name": "tasks", "file": "tasks.py",
                                  "apart": True, "impl_imported": False, "program": "tasks_impl.py"})

    def test_a_directory_that_cannot_hold_bytecode_still_runs(self):
        (self.scripts / "__pycache__").write_text("not a directory")
        done = self.python("tasks.py", "prs", "--owner", OWNER)
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {"prs": []}), done.stderr)
        self.assertEqual(done.stderr, "")
        self.assertTrue((self.scripts / "tasks_impl.py").is_file())



def tree(root):
    """Every entry below root with its content and its whole stat but the access time: any write shows."""
    found = {}
    for path in sorted([root, *root.rglob("*")]):
        info = path.lstat()
        found[str(path)] = (info.st_mode, info.st_ino, info.st_nlink, info.st_uid, info.st_gid, info.st_size,
                            info.st_mtime_ns, info.st_ctime_ns, path.read_bytes() if path.is_file() else None)
    return found


class Ledger(Scripts):
    def setUp(self):
        super().setUp()
        self.task = {"id": TASK, "slug": "fixture", "owner": OWNER, "topic": "t", "state": "queued", "attempts": [],
                     "history": [], "contract": "envelope-v1", "note": "\u2028 non-ASCII \u00e9"}
        (self.root / TASK).mkdir(mode=0o700)
        (self.root / TASK / "task.json").write_text(json.dumps(self.task, ensure_ascii=False, indent=2) + "\n")
        (self.root / ".lock").touch(0o600)

    def client_config(self, config):
        path = self.base / "client.json"
        path.write_text(config if isinstance(config, str) else json.dumps(config))
        self.env["COS_LEDGER_CONFIG"] = str(path)

    def show(self, **options):
        return self.python("tasks.py", "show", TASK, **options)


class ShowTest(Ledger):
    """show takes the shared lock and writes nothing."""

    def assert_shown(self, done):
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(json.loads(done.stdout), {"task": self.task})

    def test_show_leaves_the_ledger_and_the_client_state_untouched(self):
        for config in (None, {"backend": "files", "boundary": "personal"},
                       {"backend": "dual", "boundary": "personal", "ledger_root": str(self.root)}):
            with self.subTest(config=config):
                if config:
                    self.client_config(config)
                before = tree(self.root)
                self.assert_shown(self.show())
                self.assertEqual(tree(self.root), before)
                self.assertFalse((self.base / "client-state").exists())

    def test_show_creates_no_lock_file_and_no_ledger(self):
        (self.root / ".lock").unlink()
        before = tree(self.root)
        self.assert_shown(self.show())
        self.assertEqual(tree(self.root), before)
        self.env["COS_STATE_DIR"] = str(self.base / "absent")
        done = self.show()
        self.assertEqual(done.returncode, 1)
        self.assertIn("No such file or directory", json.loads(done.stderr)["error"])
        self.assertFalse((self.base / "absent").exists())

    def test_show_refuses_a_lock_that_is_no_regular_file_as_a_writer_does(self):
        lock, journal = self.root / ".lock", ("journal", "--owner", OWNER, "--text", "x")
        real = self.base / "real-lock"
        real.touch(0o600)
        kinds = {"link": lambda: lock.symlink_to(real), "dangling link": lambda: lock.symlink_to(self.base / "none"),
                 "directory": lock.mkdir, "fifo": lambda: os.mkfifo(lock, 0o600)}
        for kind, make in kinds.items():
            with self.subTest(lock=kind):
                lock.rename(self.base / ("before " + kind))
                make()
                before = lock.lstat()
                for argv in (("show", TASK), journal):
                    process = subprocess.Popen([sys.executable, "tasks.py", *argv], cwd=self.scripts, env=self.env,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        out, err = process.communicate(timeout=20)
                    finally:
                        process.kill()
                        process.communicate()
                    self.assertEqual((process.returncode, out), (1, ""), argv[0])
                    self.assertEqual(list(json.loads(err)), ["error"])
                self.assertEqual(lock.lstat(), before)

    def test_show_runs_beside_another_reader(self):
        with (self.root / ".lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            self.assert_shown(self.show())

    def test_a_writer_finishes_while_shows_run(self):
        self.task["note"] = "x" * (1 << 20)   # more than a pipe holds: show blocks until its output is read
        (self.root / TASK / "task.json").write_text(json.dumps(self.task, indent=2) + "\n")
        stalled = [subprocess.Popen([sys.executable, "tasks.py", "show", TASK], cwd=self.scripts, env=self.env,
                                    stdout=subprocess.PIPE) for _ in range(3)]
        try:
            for process in stalled:
                self.assertEqual(process.stdout.read(1), b"{")   # it has read the task and is printing
            with (self.root / ".lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # no show holds the lock while it prints
            done = self.python("tasks.py", "journal", "--owner", OWNER, "--text", "written beside show")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(all(process.poll() is None for process in stalled))
        finally:
            for process in stalled:
                process.communicate()

    def test_show_still_waits_for_a_writer(self):
        with (self.root / ".lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            waiting = subprocess.Popen([sys.executable, "tasks.py", "show", TASK], cwd=self.scripts, env=self.env,
                                       stdout=subprocess.PIPE, text=True)
            with self.assertRaises(subprocess.TimeoutExpired):
                waiting.wait(timeout=1.5)
            self.task["topic"] = "changed under the lock"
            (self.root / TASK / "task.json").write_text(json.dumps(self.task))
        self.assertEqual(json.loads(waiting.communicate(timeout=60)[0]), {"task": self.task})

    def test_a_client_config_this_build_cannot_run_refuses_show_as_it_refuses_a_writer(self):
        personal = {"boundary": "personal"}
        for config in ({**personal, "backend": "dynamodb"}, {**personal, "backend": "dual", "reads": "cache"},
                       {**personal, "backend": "files", "reads": "remote"}, {**personal, "backend": ["dual"]},
                       {**personal, "reads": None}, {"backend": "dual", "boundary": "other"}, "{", "[]"):
            with self.subTest(config=config):
                self.client_config(config)
                shown = self.show()
                writer = self.python("tasks.py", "journal", "--owner", OWNER, "--text", "x")
                self.assertEqual(shown.returncode, 1, shown.stdout)
                self.assertEqual((shown.returncode, shown.stdout, shown.stderr),
                                 (writer.returncode, writer.stdout, writer.stderr))

    def test_a_work_host_refuses_show_under_a_personal_config(self):
        self.client_config({"backend": "dual", "boundary": "personal"})
        answer = self.snippet("""
import contextlib, io, json, os, socket, types
import ledger_client, tasks
def show(host):
    os.uname, socket.gethostname = lambda: types.SimpleNamespace(nodename=host), lambda: host
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err): code = tasks.main(["show", %r])
    return [code, bool(out.getvalue()), "is a work host" in err.getvalue()]
overlay = os.path.join(os.environ["DESKSTACK_SITE_DIR"], "work-hosts.json")
hosts = sorted(json.load(open(overlay))["work_hosts"])
print(json.dumps([show("home"), [show(host) for host in hosts], show(hosts[0].upper() + ".local"),
                  all(tasks.site_module().listed_work_host(host) for host in hosts)]))
""" % TASK)
        refused = [1, False, True]
        self.assertEqual(answer, [[0, True, False], [refused] * 3, refused, True])


class WriterTest(Ledger):
    """A writer loads the modules it needs before it takes the exclusive lock, which every other command waits for."""

    MODULES = ["agy", "hashlib", "placement", "quota", "secrets", "skill_triggers", "subprocess", "tempfile", "uuid"]

    def test_a_writer_waiting_for_the_ledger_has_loaded_its_modules_already(self):
        loaded, module = self.base / "loaded", self.scripts / "placement.py"
        with module.open("a") as stream:
            stream.write("\nopen(%r, 'w').close()\n" % str(loaded))
        with (self.root / ".lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            writer = subprocess.Popen([sys.executable, "tasks.py", "handoff", TASK, "--owner", OWNER, "--to",
                                       "fixture#next", "--note", "n"], cwd=self.scripts, env=self.env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(writer.communicate)
            self.addCleanup(writer.kill)
            deadline = time.monotonic() + 20
            while not loaded.exists() and writer.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(loaded.exists(), "placement.py is not loaded while the writer waits for the lock")
            module.write_text("raise RuntimeError('deployed while an older command waited')\n")
        out, err = writer.communicate(timeout=60)
        self.assertEqual(writer.returncode, 0, err)
        self.assertEqual(json.loads(out)["task"]["owner"], "fixture#next")

    def test_no_module_is_loaded_under_the_exclusive_lock(self):
        self.task.update(cwd=str(self.base), acceptance=["a"], max_attempts=3)
        (self.root / TASK / "task.json").write_text(json.dumps(self.task))
        mine = [TASK, "--owner", OWNER]
        journal = ["journal", "--owner", OWNER, "--text", "x"]
        pr = ["pr", *mine, "--url", "https://github.com/o/r/pull/1"]
        for argv in (["placement-prune", *mine, "--hc-session", "default"], ["list", "--owner", OWNER], journal, pr,
                     ["pr_gate.ledger", *journal], ["pr_gate.ledger", *pr], ["reported", *mine, "--note", "n"],
                     ["criteria", *mine, "--acceptance", "b", "--note", "n"],
                     ["handoff", *mine, "--to", OWNER, "--note", "n"],
                     ["update", *mine, "--state", "needs-user", "--note", "n"],
                     ["update", *mine, "--state", "retry", "--note", "n"]):
            with self.subTest(command=argv[0], state=argv[-3]):
                found = self.snippet("""
import contextlib, io, json, sys
import ledger_store
argv = %r
if argv[0] == "pr_gate.ledger":
    import pr_gate
    command = lambda: pr_gate.ledger(argv[1:])
else:
    import tasks
    command = lambda: tasks.main(argv)
real, held = ledger_store.FileStore.lock, []
@contextlib.contextmanager
def lock(store):
    with real(store):
        before = set(sys.modules)
        try: yield
        finally: held.append(sorted((set(sys.modules) - before) & set(%r)))
ledger_store.FileStore.lock = lock
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()): command()
print(json.dumps(held))
""" % (argv, self.MODULES))
                self.assertEqual(found, [[]])


# Runs one command as the script does (tasks.py is __main__, so placement's `import tasks` is a second copy) and
# prints [exit code, what was loaded under the exclusive lock, requests sent]. "Loaded" is every module body that
# ran, also one kept out of sys.modules, and every name new in sys.modules. The answer to a request is made up;
# all before it is the code of a real host: the cached session, the signature, the name lookup.
DUAL_PROBE = r"""
import contextlib, io, json, runpy, socket, sys, urllib.request
import ledger_store
argv, loaded, sent, holding = json.loads(sys.argv[1]), [], [], []
def urlopen(request, timeout=None):
    socket.getaddrinfo("localhost", 443)
    sent.append(request.full_url)
    return contextlib.nullcontext(io.BytesIO(b'{"result": {}}'))
urllib.request.urlopen = urlopen   # before ledger_client is loaded, which binds it
def audit(name, args):
    if name == "exec" and holding and getattr(args[0], "co_name", "") == "<module>" and args[0].co_filename != "<string>":
        loaded.append(args[0].co_filename.rsplit("/", 1)[-1])
sys.addaudithook(audit)
real = ledger_store.FileStore.lock
@contextlib.contextmanager
def lock(store):
    with real(store):
        before = set(sys.modules)
        holding.append(True)
        try: yield
        finally:
            holding.clear()
            loaded.extend(sorted(set(sys.modules) - before))
ledger_store.FileStore.lock = lock
code = 0
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    if argv[0] == "pr_gate.ledger":
        import pr_gate
        pr_gate.ledger(argv[1:])
    else:
        sys.argv = ["tasks.py", *argv]
        try: runpy.run_path("tasks.py", run_name="__main__")
        except SystemExit as stop: code = stop.code
print(json.dumps([code, loaded, len(sent), sorted(sys.modules)]))
"""


class DualWriterTest(Ledger):
    """WriterTest for a host whose client config mirrors every write to the service (backend dual, reads remote)."""

    MINE = [TASK, "--owner", OWNER]
    ATTEMPT = {"number": 1, "kind": "claude", "route": "hc", "pane": "t5", "terminal_id": "t5", "nonce": "0" * 16,
               "model": "opus", "effort": "high"}

    def setUp(self):
        super().setUp()
        controller = "arn:aws:iam::123456789012:role/cos-ledger-controller"
        self.client_config({"schema": 1, "boundary": "personal", "backend": "dual", "reads": "remote",
                            "region": "ap-northeast-1", "source_profile": "test", "session_name": "test",
                            "ledger_root": str(self.root), "roles": {"controller": controller},
                            "urls": {name: "https://" + name[0] * 32 + ".lambda-url.ap-northeast-1.on.aws/"
                                     for name in ("control", "read", "work")}})
        creds = self.base / "client-state" / "creds"
        creds.mkdir(mode=0o700, parents=True)
        (creds / "controller.json").write_text(json.dumps(
            {"role": controller, "session": "test", "expires": time.time() + 3600, "access_key": "AKIDTEST",
             "secret_key": "test", "session_token": "test"}))
        self.task.update(cwd=str(self.base), acceptance=["a"], max_attempts=3)

    def probe(self, *argv, **task):
        (self.root / TASK / "task.json").write_text(json.dumps({**self.task, **task}, indent=2) + "\n")
        done = self.python("-c", DUAL_PROBE, json.dumps(argv))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_mirrored_write_loads_no_module_under_the_exclusive_lock(self):
        pr = ["pr", *self.MINE, "--url", "https://github.com/o/r/pull/1"]
        running = {"state": "running", "attempts": [self.ATTEMPT]}
        for argv, task in ((pr, {}), (["pr_gate.ledger", *pr], {}), (["reported", *self.MINE, "--note", "n"], {}),
                           (["criteria", *self.MINE, "--acceptance", "b", "--note", "n"], {}),
                           (["handoff", *self.MINE, "--to", OWNER, "--note", "n"], {}),
                           (["update", *self.MINE, "--state", "needs-user", "--note", "n"], {}),
                           (["update", *self.MINE, "--state", "cancelled", "--note", "n"], {}),
                           (["update", *self.MINE, "--state", "retry", "--note", "n", "--evidence", "e"], running),
                           (["update", *self.MINE, "--state", "reviewing", "--note", "n", "--evidence", "e"], running)):
            with self.subTest(command=argv[0], state=argv[-5:]):
                code, loaded, sent, _ = self.probe(*argv, **task)
                self.assertEqual((code, loaded), (0, []))
                self.assertGreater(sent, 0, "the write was not mirrored")

    def test_a_refused_update_loads_no_module_under_the_exclusive_lock(self):
        """Both reach the modules in question, then refuse this fixture: no hc shows its worker, no file its lineage."""
        mine = ["update", *self.MINE, "--note", "n", "--evidence", "e", "--state"]
        origin = {"request_key": "k", "action_id": "a", "source_sha256": "0" * 64}
        for state, task in (("running", {"state": "starting", "quota_policy": "auto-v1"}),
                            ("retry", {"state": "running", "origin": origin})):
            with self.subTest(state=state):
                code, loaded, _, modules = self.probe(*mine, state, attempts=[self.ATTEMPT], **task)
                self.assertEqual((code, loaded), (1, []))
                self.assertIn("quota", modules)

    def test_commands_that_mirror_nothing_do_not_load_the_mirrors_modules(self):
        for argv in (["journal", "--owner", OWNER, "--text", "x"], ["show", TASK]):
            with self.subTest(command=argv[0]):
                code, _, sent, modules = self.probe(*argv)
                self.assertEqual((code, sent), (0, 0))
                self.assertEqual({"sigv4", "xml.etree.ElementTree", "placement", "quota"} & set(modules), set())

    def test_a_mirror_that_cannot_be_loaded_never_stops_a_write(self):
        (self.scripts / "aws_creds.py").write_text("raise RuntimeError('broken deploy')\n")
        done = self.python("tasks.py", "reported", *self.MINE, "--note", "n")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(len(list((self.base / "client-state" / "outbox").glob("*.json"))), 1)


class PreloadTableTest(Ledger):
    def test_retry_does_not_need_the_sibling_modules(self):
        self.task.update(state="running", attempts=[DualWriterTest.ATTEMPT], max_attempts=3)
        for name in ("agy", "placement", "procid", "quota", "skill_triggers"):
            with self.subTest(broken=name):
                (self.root / TASK / "task.json").write_text(json.dumps(self.task))
                module = self.scripts / (name + ".py")
                whole = module.read_text()
                module.write_text("raise RuntimeError('broken deploy')\n")
                done = self.python("tasks.py", "update", TASK, "--owner", OWNER, "--state", "retry", "--note", "n",
                                   "--evidence", "e")
                module.write_text(whole)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                self.assertEqual(json.loads(done.stdout)["task"]["state"], "retry")

    def test_every_row_belongs_to_a_command_that_takes_the_exclusive_lock(self):
        import tasks

        class Reached(Exception):
            pass
        valid = {line[0]: line for line in reversed(list(command_lines(tasks.parser()))) if line and line[0]}
        valid.update({"update " + state: ["update", TASK, "--state", state, "--note", "n"]
                      for state in tasks.TRANSITIONS if state != "queued"})
        (self.root / ".lock").unlink()
        for row in tasks.PRELOADED:
            with self.subTest(row=row), mock.patch.dict(os.environ, self.env), \
                    mock.patch.object(tasks, "run", side_effect=ValueError), \
                    mock.patch.object(tasks.ledger_store.FileStore, "lock", side_effect=Reached), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(Reached):
                    tasks.main(valid[row])


class LazyModuleTest(Ledger):
    RARE = ["agy", "placement", "procid", "quota", "skill_triggers", "subprocess", "uuid"]

    def test_everyday_readers_load_none_of_the_rare_modules(self):
        for argv in (["show", TASK], ["inbox", TASK, "--owner", OWNER], ["prs", "--owner", OWNER],
                     ["list", "--owner", OWNER]):
            with self.subTest(command=argv[0]):
                loaded = self.snippet("""
import contextlib, io, json, sys
import tasks
with contextlib.redirect_stdout(io.StringIO()): code = tasks.main(%r)
print(json.dumps([code, [name for name in %r if name in sys.modules]]))
""" % (argv, self.RARE))
                self.assertEqual(loaded, [0, []])

    def test_a_lazy_module_is_the_real_one_for_reads_patches_and_threads(self):
        answer = self.snippet("""
import json, sys
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
import tasks
with mock.patch.object(tasks.placement, "LIMIT", 7):
    import placement
    patched = [placement.LIMIT, tasks.placement.LIMIT]
before = tasks.quota
with ThreadPoolExecutor(16) as pool: seen = set(pool.map(lambda _: tasks.quota.owner_request, range(64)))
import quota
print(json.dumps({"patched": patched, "restored": placement.LIMIT, "same": tasks.placement is placement,
                  "seen": seen == {quota.owner_request}, "old": before.owner_request is quota.owner_request,
                  "base": issubclass(tasks.SnapshotHc, placement.Hc), "absent": hasattr(tasks, "no_such_name")}))
""")
        self.assertEqual(answer, {"patched": [7, 7], "restored": 2 * 1024 * 1024, "same": True, "seen": True,
                                  "old": True, "base": True, "absent": False})

    def test_siblings_load_by_file_when_their_directory_is_not_on_the_path(self):
        for first in ("placement", "quota", "skill_triggers", "agy"):
            with self.subTest(first=first):
                done = subprocess.run([sys.executable, "-c", """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("elsewhere", sys.argv[1] + "/tasks.py")
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
assert sys.argv[1] not in sys.path
print(getattr(module, sys.argv[2]).__file__)
""", str(self.scripts), first], cwd=self.base, env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout.strip()), (0, str(self.scripts / (first + ".py"))),
                                 done.stderr)

    def test_settle_help_carries_placements_evidence_class(self):
        answer = self.snippet("""
import contextlib, io, json
import tasks
out = io.StringIO()
with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit): tasks.parser().parse_args(["settle", "--help"])
print(json.dumps([" ".join(out.getvalue().split()), tasks.placement.SETTLEMENT_EVIDENCE_CLASS]))
""")
        self.assertIn(answer[1], answer[0])



def sample_value(action):
    if action.choices:
        return list(action.choices)[0]
    return "7" if getattr(action.type, "__name__", "") in ("positive", "int") else "value"


def spelled(action):
    """The arguments that give action once."""
    if not action.option_strings:
        return [sample_value(action)]
    return [action.option_strings[0]] + ([] if action.nargs == 0 else [sample_value(action)])


def command_lines(full):
    """Valid and invalid argument lists for every command, derived from the full parser's own definitions."""
    commands = next(action for action in full._actions if action.dest == "command").choices
    yield from ([], ["--help"], ["-h"], ["no-such-command"], ["--owner", "x"], ["--", "show", "x"], ["sho", "x"], [""])
    for name, cmd in commands.items():
        actions = [action for action in cmd._actions if action.dest != "help"]
        groups = [group._group_actions for group in cmd._mutually_exclusive_groups]
        grouped = [action for group in groups for action in group]
        required = [action for action in actions if action.required and action not in grouped]
        required += [group[0] for group, owner in zip(groups, cmd._mutually_exclusive_groups) if owner.required]
        valid = [name] + [word for action in required for word in spelled(action)]
        yield valid
        yield from ([name], [name, "--help"], valid + ["-h"], ["--help", name], valid + ["extra"], valid + ["--no-such"],
                    ["--no-such"] + valid, valid + ["--"])
        for action in required:   # each required argument left out
            yield [name] + [word for other in required if other is not action for word in spelled(other)]
        for action in actions:
            given = [] if action in required else spelled(action)
            yield valid + given
            if action.option_strings:
                option = action.option_strings[0]
                yield valid + given + spelled(action)       # given twice
                yield valid + [option]                      # no value
                yield valid + [option, ""]                  # refused by nonempty
                yield valid + [option + "=not-a-choice"]
                yield valid + [option[:-1]] + spelled(action)[1:]   # abbreviated


class OneCommandParserTest(unittest.TestCase):
    """parse_arguments answers every command line as the full parser does, to the byte."""

    @staticmethod
    def outcome(parse, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = list(vars(parse(argv)).items())
            except SystemExit as stop:
                result = ["exit", stop.code]
        return result, out.getvalue(), err.getvalue()

    def test_every_command_line_parses_fails_and_helps_as_with_the_full_parser(self):
        import tasks
        seen, parsed, refused, helped = set(), set(), 0, 0
        once = functools.cache(tasks.parser)   # parsing leaves a parser as it was; building one takes 30 ms
        with mock.patch.object(sys, "argv", ["tasks.py"]), \
                mock.patch.object(tasks, "parser", lambda only=None: once(only)):
            for argv in command_lines(tasks.parser()):
                if tuple(argv) in seen:
                    continue
                seen.add(tuple(argv))
                expected = self.outcome(tasks.parser().parse_args, argv)
                self.assertEqual(self.outcome(tasks.parse_arguments, argv), expected, argv)
                if expected[0][0] != "exit":
                    parsed.add(dict(expected[0])["command"])
                refused += expected[0] == ["exit", 2]
                helped += expected[0] == ["exit", 0]
        commands = next(action for action in tasks.parser()._actions if action.dest == "command").choices
        self.assertEqual(parsed, set(commands), "a command has no valid sample")
        self.assertGreater(refused, len(commands))
        self.assertGreater(helped, len(commands))

    def test_a_valid_command_line_builds_one_command(self):
        import tasks
        built = []
        real = tasks.parser
        with mock.patch.object(tasks, "parser", side_effect=lambda only=None: built.append(only) or real(only)):
            tasks.parse_arguments(["show", TASK])
            self.assertEqual(built, ["show"])
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                tasks.parse_arguments(["show"])
        self.assertEqual(built, ["show", "show", None])
        narrow = next(action for action in real("show")._actions if action.dest == "command")
        self.assertEqual(list(narrow.choices), ["show"])


if __name__ == "__main__":
    unittest.main()
