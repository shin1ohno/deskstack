#!/usr/bin/env python3
"""Run the ledger's own test suites on one backend (M9 plan d6f96c738c684dad T4, gate G2).

    m9_suites.py --backend files|remote-inproc --out <dir> [--jobs N] [--allowed-skips FILE] [module ...]

Every test_*.py beside this file runs in a process of its own, as in CI (test_mutate_*.py only when named). Prints one
JSON object {"backend", "modules", "passed", "failed": [test], "exempt": [{"test", "reason"}]} and exits 0 only when
failed is empty. <dir> gets <module>.json (every result, the skips, what reached the service) and <module>.txt (the
output, also printed when the module failed). A module that dies, runs out of time or runs no test is a failed entry.

With --allowed-skips a skipped test is a failed entry too, unless the file lists it. The file is a list of
{"test", "reason", "why"}: a test, or a class or module of tests, the reason they are skipped with, and why that is
acceptable. An entry that names no test of a module that ran is a failed entry.

On remote-inproc a test's ledger is one whose service is authoritative (remote_store.py), over the in-process
transport. The suites were written for files, so the process of a module is prepared (`Service`):
- ledger_store.open() gives each ledger root of the test a service of its own, and so does every process the test
  starts with COS_STATE_DIR. A test that names an existing client config keeps it, and so does the default ledger
  root, which RemoteStore refuses to open.
- The controller ids of the fixtures ("controller", "fixture#owner") read as ids of other hosts, which tasks.py gives
  only to Macs ("mac.<name>/..."). Every id but those belongs to the host of the test.
- A task.json that the test wrote itself is first registered in the service (the kernel's `mirror`, as the dual write
  does). A record without an owner, a history, an attempt's number or an origin's request_key and action_id, which
  tasks.py always writes, gets them there.
- A record that the test saves with tasks.save_task is registered the same way when the service's own rules refuse
  it. The program's saves are never helped: only a call from a test file counts as the test's.

A test that cannot pass on remote-inproc may be named in m9-suite-exemptions.json, a list of {"test", "reason"}. It is
then not run there, and still runs on files. An entry without a reason, or that names no test, fails the run.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
BACKENDS = ("files", "remote-inproc")
EXEMPTIONS = HERE / "m9-suite-exemptions.json"
MODULE_SECONDS = 1800
REGISTRATIONS = 10   # tries to register a fixture with a service that is busy
OWNER = "/fixture#w1:p1"
HOST = re.compile(r"(mac\.[A-Za-z0-9+=,.@_-]+)(?:[/#].*)?", re.S)   # the session of a host-qualified controller id
HOME = Path.home()   # of the runner, before a test names another
CONFIG_ENV, STATE_ENV, ROOT_ENV = "COS_LEDGER_CONFIG", "COS_LEDGER_STATE", "COS_STATE_DIR"


def read_exemptions(path):
    """[{"test", "reason"}] of the exemption file; ValueError when an entry has no test name or no reason."""
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    for entry in entries:
        if set(entry) != {"test", "reason"} or not all(isinstance(text, str) and text.strip()
                                                       for text in entry.values()):
            raise ValueError(f"{path}: an exemption is a test name and the reason: {json.dumps(entry)}")
    names = [entry["test"] for entry in entries]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: a test is exempted twice")
    return entries


def read_allowed_skips(path):
    """[{"test", "reason", "why"}] of the --allowed-skips file; ValueError when an entry lacks one of them."""
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    for entry in entries:
        if set(entry) != {"test", "reason", "why"} or not all(isinstance(text, str) and text.strip()
                                                              for text in entry.values()):
            raise ValueError(f"{path}: an allowed skip is a test, its skip reason and why: {json.dumps(entry)}")
    return entries


def skip_problems(reports, allowed):
    """What is wrong with the skips of these module reports, as failed entries."""
    def covers(entry, name):
        return name == entry["test"] or name.startswith(entry["test"] + ".")
    problems = [f"{name} (skipped: {reason})" for report in reports for name, reason in report["skipped"].items()
                if not any(covers(entry, name) and entry["reason"] == reason for entry in allowed)]
    for report in reports:
        names = {*report["passed"], *report["failed"], *report["skipped"], *report["exempt"]}
        problems += [f"{entry['test']} (allowed to skip, but no such test)" for entry in allowed
                     if entry["test"].split(".")[0] == report["module"]
                     and not any(covers(entry, name) for name in names)]
    return problems


def regular(path):
    """Whether path is a file itself: no link, and no FIFO of a test, which an open would wait on for ever."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


# --- the process of one module ----------------------------------------------------------------------------

class Service:
    """A service of its own for every ledger root that the tests of this process use."""

    def __init__(self, folder, suites):
        import ledger_client
        import lambda_handler
        import ledger_core
        import ledger_store
        self.client, self.core, self.ledger_store = ledger_client, ledger_core, ledger_store
        self.handler = lambda_handler
        self.folder, self.suites = Path(folder), Path(suites).resolve()
        self.files_open = ledger_store.open
        self.roots = {}      # resolved root -> its folder
        self.known = {}      # task.json -> its stat when the service last had its content
        self.counts = {"roots": 0, "registered": 0, "refused": 0, "placed": 0, "default_root": 0}
        self.reasons = {}    # why the service refused a fixture -> how often
        self.sessions = {}   # resolved root -> the session_name in its config
        self.prepared = set()
        self.lock = threading.RLock()   # tests use threads, and the environment belongs to the whole process
        self.hosts, self.rules = 0, None

    # --- which ledgers are converted ---

    def root_of(self, root, environ):
        """The resolved root when its ledger is converted, else None."""
        named = environ.get(CONFIG_ENV)
        if named and Path(named).expanduser().exists():
            return None
        home = Path(environ.get("HOME") or HOME)
        if not named and home != HOME and (home / ".config/cos-ledger/config.json").exists():
            return None   # a home that the test made, with a client config of its own
        root = Path(root).expanduser().resolve()
        # Also the runner's own: a test that names another home may still pass on the runner's COS_STATE_DIR.
        if root in {(place / ".local/state/chief-of-staff").resolve() for place in (home, HOME, Path.home())}:
            self.counts["default_root"] += 1
            return None
        return None if (root / self.ledger_store.CONFIG_NAME).exists() else root

    def session(self, root, argv):
        """The role session of the controller that a process is for: one real host has one. This process needs none
        (one_host), so the session may change with the next process."""
        owners = [argv[index + 1] for index, word in enumerate(argv[:-1]) if word == "--owner"]
        for path in [] if owners else sorted(filter(regular, root.glob("*/task.json"))):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                owners.append(json.loads(path.read_bytes()).get("owner"))
        return next((found for found in map(self.core.model.controller_session, filter(None, owners))
                     if found and not HOST.match(found)), self.legacy_session())

    @staticmethod
    def legacy_session():
        """The legacy controller host's session (site.json legacy_session; "legacy" when the site names none, which
        then owns no unqualified id in the service either)."""
        import cos_site
        return cos_site.value("legacy_session") or "legacy"

    def environment(self, root, argv=()):
        """The variables that select root's service, which is created on first use."""
        session = self.session(root, argv) if argv or root not in self.roots else None
        if session is not None and self.sessions.get(root) != session:
            self.sessions[root] = session
            folder = self.folder / hashlib.sha256(str(root).encode()).hexdigest()[:16]
            folder.mkdir(mode=0o700, exist_ok=True)
            urls = {name: "https://" + name[0] * 32 + ".lambda-url.ap-northeast-1.on.aws/"
                    for name in ("control", "read", "work")}
            roles = {name: f"arn:aws:iam::{self.client.INPROC_ACCOUNT}:role/cos-ledger-{name}"
                     for name in ("controller", "reader", "worker")}
            (folder / "config.json").write_text(json.dumps({
                "schema": 1, "boundary": "personal", "backend": "remote", "region": "ap-northeast-1", "urls": urls,
                "roles": roles, "source_profile": "test", "session_name": session,
                "transport": "inproc",
                "inproc_store": str(folder / "service.sqlite3"), "ledger_root": str(root)}))
            self.roots[root] = folder
            self.counts["roots"] = len(self.roots)
        return {CONFIG_ENV: str(self.roots[root] / "config.json"), STATE_ENV: str(self.roots[root] / "client-state")}

    @contextlib.contextmanager
    def selected(self, root):
        saved = {name: os.environ.get(name) for name in (CONFIG_ENV, STATE_ENV)}
        os.environ.update(self.environment(root))
        try:
            yield
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def store(self, root, argv=()):
        self.environment(root, argv)
        with self.selected(root):
            store = self.files_open(root)
            remote = store.remote   # opens the in-process service under this environment
        if id(remote) not in self.prepared:
            self.prepared.add(id(remote))
            call = remote.call

            def local(*args, **options):
                with self.one_host():
                    return call(*args, **options)
            remote.call = local
        return store

    @contextlib.contextmanager
    def one_host(self):
        """Every controller id but a Mac's belongs to this host while a converted ledger's request is answered: from
        the first of the requests that run at the same time until the last."""
        model, handler = self.core.model, self.handler
        with self.lock:
            self.hosts += 1
            if self.hosts == 1:
                rules = self.rules = model.QUALIFIED_ENDPOINT, handler.QUALIFIED_ENDPOINT, handler.Caller.owns

                def owns(caller, controller):
                    return rules[2](caller, controller) if HOST.match(controller) else True
                model.QUALIFIED_ENDPOINT = handler.QUALIFIED_ENDPOINT = HOST
                handler.Caller.owns = owns
        try:
            yield
        finally:
            with self.lock:
                self.hosts -= 1
                if not self.hosts:
                    model.QUALIFIED_ENDPOINT, handler.QUALIFIED_ENDPOINT, handler.Caller.owns = self.rules

    # --- what the tests wrote ---

    def register(self, store):
        """Give the service every task.json that changed since it last had it. One that the program exported is what
        the service has already; one that is merely behind has not changed. So what differs, the test wrote."""
        with contextlib.suppress(OSError), os.scandir(store.root) as listing:
            for entry in listing:
                path = os.path.join(entry.path, "task.json")
                try:
                    if not self.ledger_store.TASK_ID.fullmatch(entry.name) or not regular(path):
                        continue
                    info = os.stat(path)
                except OSError:
                    continue
                stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
                if self.known.get(path) != stamp:
                    self.known[path] = stamp
                    self.mirror(store, path)

    def mirror(self, store, path):
        """Register one task.json; whether the service has it now."""
        error = None
        try:
            with open(path, "rb") as stream:
                task = json.loads(stream.read())
            task_id = task["id"]
            task.update({"owner": task.get("owner") or OWNER, "history": task.get("history", [])})
            for number, attempt in enumerate(task.get("attempts") or [], 1):
                attempt.setdefault("number", number)
            if task.get("origin"):
                task["origin"] = {"request_key": "fixture", "action_id": "fixture", **task["origin"]}
            forgotten = False
            for _ in range(REGISTRATIONS):
                request = self.client.mirror_request(None, json.dumps(task, ensure_ascii=False).encode(), "fixture")
                try:
                    store.remote.call(request["function"], request["op"], **request["arguments"])
                    self.counts["registered"] += 1
                    return True
                except (self.core.model.Conflict, self.core.model.Rejected) as refused:
                    error = refused   # an earlier state, or another history: not a change of the task but another one
                    if forgotten:
                        break
                    forgotten = True
                    self.forget(store, task_id)
                    self.first_of_each_pane(store, task)
                except self.core.model.Unavailable as busy:
                    error = busy
                    time.sleep(0.2)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, self.client.Forbidden,
                self.core.model.LedgerError) as refused:
            error = refused
        self.counts["refused"] += 1   # not a task the service can hold: the test sees what the program makes of it
        reason = f"{type(error).__name__}: {str(error)[:160]}"
        self.reasons[reason] = self.reasons.get(reason, 0) + 1
        return False

    def first_of_each_pane(self, store, task):
        """Register a task whose attempts share a pane without the repeats first: the kernel takes a pane once per
        command, and tasks.py adds one attempt per save."""
        seen, attempts = set(), []
        for attempt in task.get("attempts") or []:
            pane = attempt.get("pane")
            attempts.append({**attempt, "pane": None} if pane and pane in seen else attempt)
            seen.add(pane)
        if attempts != (task.get("attempts") or []):
            body = json.dumps({**task, "attempts": attempts}, ensure_ascii=False).encode()
            request = self.client.mirror_request(None, body, "fixture")
            with contextlib.suppress(self.core.model.LedgerError):
                store.remote.call(request["function"], request["op"], **request["arguments"])

    @staticmethod
    def forget(store, task_id):
        """Remove every trace of the task from the service and from what the client remembers."""
        found = f"%{task_id}%"
        store.remote.store.connection.execute(
            "DELETE FROM items WHERE pk LIKE ? OR sk LIKE ? OR (pk NOT LIKE 'T#%' AND body LIKE ?)", (found,) * 3)
        for path in (store.cache_file, store.seqs_file):
            path.unlink(missing_ok=True)
        store._seqs.pop(task_id, None)
        store._bases.pop(task_id, None)

    def place(self, store, task):
        """Write a record as a test's fixture, past the rules for a save."""
        self.ledger_store.FileStore.save_task(store, task)
        self.counts["placed"] += 1
        path = str(store.task_path(task["id"]))
        info = os.stat(path)
        self.known[path] = (info.st_ino, info.st_mtime_ns, info.st_size)
        if not self.mirror(store, path):
            return
        store._bases.pop(task["id"], None)
        if hasattr(task, "base"):
            task.base = store.read_task(task["id"]).base

    # --- the seams ---

    def install(self):
        service, popen = self, subprocess.Popen

        def open_store(root=None, *, client_config=None):
            with service.lock:
                named = service.ledger_store.default_root() if root is None else root
                found = service.root_of(named, os.environ) if client_config is None else None
                if found is None:
                    return service.files_open(root, client_config=client_config)
                store = service.store(found)
                service.register(store)
                return store

        class Popen(popen):
            def __init__(self, args, *rest, env=None, **options):
                with service.lock:
                    env = self.converted(args, env)
                super().__init__(args, *rest, env=env, **options)

            @staticmethod
            def converted(args, env):
                """The environment for a process: with the service of its ledger root, when that is converted."""
                environ = dict(os.environ) if env is None else env
                root = None
                with contextlib.suppress(TypeError, ValueError, OSError):   # not a plain environment: leave it
                    argv = [os.fspath(word) for word in args] if isinstance(args, (list, tuple)) else []
                    named = argv[argv.index("--state-dir") + 1] if "--state-dir" in argv[:-1] else environ.get(ROOT_ENV)
                    root = service.root_of(named, environ) if named and os.path.isdir(named) else None
                if root is None:
                    return environ
                service.register(service.store(root, argv))
                return {**environ, **service.environment(root)}

        self.ledger_store.open, subprocess.Popen = open_store, Popen
        import tasks
        save_task = tasks.save_task

        def save(root, task, **options):
            if Path(sys._getframe(1).f_code.co_filename).resolve().parent != service.suites or not Path(
                    sys._getframe(1).f_code.co_filename).name.startswith("test_"):
                return save_task(root, task, **options)
            try:
                return save_task(root, task, **options)
            except ValueError:
                store = tasks.ledger_at(root)
                if not tasks.service_authoritative(store):
                    raise
                return service.place(store, task)
        tasks.save_task = save

    def summary(self):
        """The counts, and the events and leases that the services of this process hold: the proof that they ran."""
        import sqlite3
        found = {"saves": 0, "mirrors": 0, "leases": 0}
        for folder in self.roots.values():
            path = folder / "service.sqlite3"
            if not path.exists():
                continue
            with contextlib.closing(sqlite3.connect(path)) as connection:
                for sk, body in connection.execute("SELECT sk, body FROM items WHERE sk LIKE 'EV#%' OR sk = 'LEASE'"):
                    if sk == "LEASE":
                        found["leases"] += 1
                    else:
                        found["mirrors" if '"source\\":\\"fixture\\"' in body else "saves"] += 1
        return {**self.counts, **found, "refusals": self.reasons}


def name_of(test):
    """The test's name, also when the case keeps a field of its own in `id`."""
    return test.id() if callable(test.id) else unittest.TestCase.id(test)


class Result(unittest.TextTestResult):
    """Which tests passed, failed and were skipped. A failed subtest fails its test."""

    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.ran, self.bad, self.skips = [], set(), {}

    def startTest(self, test):
        self.ran.append(name_of(test))
        super().startTest(test)

    def addError(self, test, err):
        self.bad.add(name_of(test))   # also a class's or module's fixture, which no startTest announced
        super().addError(test, err)

    def addFailure(self, test, err):
        self.bad.add(name_of(test))
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.bad.add(name_of(test))
        super().addSubTest(test, subtest, err)

    def addUnexpectedSuccess(self, test):
        self.bad.add(name_of(test))
        super().addUnexpectedSuccess(test)

    def addSkip(self, test, reason):
        self.skips[name_of(test)] = reason
        super().addSkip(test, reason)


def flat(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flat(test)
        else:
            yield test


def run_module(name, backend, suites, exempt, report):
    """Run one module in this process and write its results to report."""
    sys.path.insert(0, str(suites))
    if str(HERE) not in sys.path:
        sys.path.append(str(HERE))
    os.umask(0o022)   # as in CI
    with tempfile.TemporaryDirectory(prefix="m9-suites-") as folder:
        service = None
        if backend == "remote-inproc":
            service = Service(folder, suites)
            service.install()
        started = time.monotonic()
        tests = list(flat(unittest.defaultTestLoader.loadTestsFromName(name)))
        names = {name_of(test) for test in tests}
        chosen = unittest.TestSuite(test for test in tests if name_of(test) not in exempt)
        result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(chosen)
        passed = [test for test in result.ran if test not in result.bad and test not in result.skips]
        Path(report).write_text(json.dumps({
            "module": name, "backend": backend, "seconds": round(time.monotonic() - started, 1), "passed": passed,
            "failed": sorted(result.bad), "skipped": result.skips, "exempt": sorted(names & set(exempt)),
            **({"service": service.summary()} if service else {})}, indent=1) + "\n", encoding="utf-8")


# --- the run ------------------------------------------------------------------------------------------------

def run(args, exemptions):
    """[the report of each module], in order."""
    names = args.modules or sorted(path.stem for path in args.suites.glob("test_*.py")
                                   if not path.name.startswith("test_mutate_"))
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    exempt = json.dumps([entry["test"] for entry in exemptions] if args.backend != "files" else [])
    path = os.pathsep.join(filter(None, [str(args.suites), str(HERE), os.environ.get("PYTHONPATH")]))
    # As in CI: a terminal of this skill names the live ledger, its task and its work directory in COS_* variables.
    environ = {name: value for name, value in os.environ.items()
               if not name.startswith("COS_") or name == "COS_LEDGER_DYNAMODB_ENDPOINT"}

    def one(name):
        report, output = args.out / (name + ".json"), args.out / (name + ".txt")
        report.unlink(missing_ok=True)
        argv = [sys.executable, str(Path(__file__).resolve()), "--backend", args.backend, "--out", str(args.out),
                "--suites", str(args.suites), "--run-module", name, "--exempt", exempt]
        with open(output, "w", encoding="utf-8") as stream:
            try:
                code = subprocess.run(argv, env={**environ, "PYTHONPATH": path}, stdin=subprocess.DEVNULL,
                                      stdout=stream, stderr=subprocess.STDOUT, timeout=args.timeout).returncode
            except subprocess.TimeoutExpired:
                code = f"timeout after {args.timeout} s"
        if code != 0 or not report.exists():
            return {"module": name, "passed": [], "failed": [f"{name} (ended with {code})"], "skipped": {},
                    "exempt": []}
        found = json.loads(report.read_text(encoding="utf-8"))
        if not any(found[key] for key in ("passed", "failed", "skipped", "exempt")):
            found["failed"] = [f"{name} (ran no test)"]
        return found

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        return list(pool.map(one, names))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--backend", choices=BACKENDS, required=True)
    cli.add_argument("--out", type=Path, required=True, help="Directory for the results and outputs of each module")
    cli.add_argument("--jobs", type=int, default=4, help="Modules at a time (default 4, as CI)")
    cli.add_argument("--timeout", type=float, default=MODULE_SECONDS, help="Seconds for one module")
    cli.add_argument("--suites", type=Path, default=HERE, help="Directory of the test files (default: this one)")
    cli.add_argument("--exemptions", type=Path, default=EXEMPTIONS)
    cli.add_argument("--allowed-skips", type=Path, help="Fail on every skipped test that this file does not list")
    cli.add_argument("modules", nargs="*", help="Only these modules")
    cli.add_argument("--run-module", help=argparse.SUPPRESS)
    cli.add_argument("--exempt", help=argparse.SUPPRESS)
    args = cli.parse_args(argv)
    args.suites = args.suites.resolve()
    if args.run_module:
        run_module(args.run_module, args.backend, args.suites, json.loads(args.exempt),
                   args.out / (args.run_module + ".json"))
        return 0
    try:
        exemptions = read_exemptions(args.exemptions)
        allowed = read_allowed_skips(args.allowed_skips) if args.allowed_skips else None
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print(f"m9_suites.py: {error}", file=sys.stderr)
        return 2
    reports = run(args, exemptions)
    for report in reports:
        if report["failed"]:
            print((args.out / (report["module"] + ".txt")).read_text(encoding="utf-8", errors="replace"),
                  file=sys.stderr)
    found = {name for report in reports for name in report["exempt"]}
    failed = [name for report in reports for name in report["failed"]]
    if args.backend != "files" and not args.modules:
        failed += [f"{entry['test']} (exempted, but no such test)" for entry in exemptions
                   if entry["test"] not in found]
    if allowed is not None:
        failed += skip_problems(reports, allowed)
    skipped = {name: reason for report in reports for name, reason in report["skipped"].items()}
    for name, reason in skipped.items():
        print(f"skipped {name}: {reason}", file=sys.stderr)
    print(json.dumps({"backend": args.backend, "modules": len(reports),
                      "passed": sum(len(report["passed"]) for report in reports), "failed": failed,
                      "exempt": [entry for entry in exemptions if entry["test"] in found]}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
