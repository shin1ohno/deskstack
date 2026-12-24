"""Remote reads (ledger design section 13, M7) against the in-process handler (remote-inproc).

- Parity: with "reads": "remote", `tasks.py list` (with and without --all), `prs`, `linear-audit`,
  reconcile-scan.py, pr_gate.py sweep and board.rb give exactly what they give from the files over the same
  ledger, and reads.json shows that the read function answered; `ledger_client.py reads parity` agrees.
- Fallback: the files answer on a timeout, an unreachable function, an open breaker, a stale feed cursor and a
  pending outbox. Each case has a negative control: the same scenario run on a copy of the scripts with that
  fallback removed must fail its check.
- Default: without "reads" (backend dual as on lab-dev today) nothing is read remotely.
- Hooks: `watch.py status` never reads the service, so the hook module answers within 1 s with the network
  off (unshare -rn).
- Latency: `tasks.py list` p95 with a warm read cache against the in-process handler.

Set COS_LEDGER_EVIDENCE=<dir> to keep each case's record there.
"""

import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client  # noqa: E402
import ledger_model  # noqa: E402
import test_ledger_dual as dual  # noqa: E402

OWNER = dual.OWNER
HOOK = HERE.parents[2] / "hooks" / "cos-watch-status.rb"
UNSHARE = shutil.which("unshare")


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def real_ruby():
    """The interpreter behind the ruby on PATH: version-manager shims need the real HOME, the cases change it."""
    found = shutil.which("ruby")
    if not found:
        return None
    done = subprocess.run([found, "-e", "print RbConfig.ruby"], capture_output=True, text=True, timeout=30)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


RUBY = real_ruby()


def save(name, data):
    folder = dual.evidence_dir()
    if folder is not None:
        (folder / name).write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def private_tmp(test):
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    base = Path(directory.name)
    os.chmod(base, 0o700)
    return base


class Service:
    """The remote-inproc service for a fixture ledger written as plain task.json files (test_watch, test_board).

    sync() mirrors every task.json that changed since the last sync through the control function, exactly as
    the dual write does (ledger_client.mirror_request), so the read function then holds the same tasks."""

    def __init__(self, base, root, reads="remote"):
        self.base, self.root = Path(base), Path(root)
        os.chmod(self.base, 0o700)
        self.config = self.base / "client-config.json"
        self.client_state = self.base / "client-state"
        self.store = self.base / "service.sqlite3"
        self.fail_flag = self.base / "fail"
        self.sent = {}
        self.refused = set()   # fixtures the kernel refuses to mirror; the dual write would park them
        self.write_config(reads=reads)

    def write_config(self, **override):
        """The client config; each call starts from the defaults (reads "remote") plus override."""
        config = {"schema": 1, "boundary": "personal", "backend": "dual", "reads": "remote", "region": "ap-northeast-1",
                  "urls": dual.URLS, "roles": dual.ROLES, "source_profile": "test", "session_name": "lab-dev",
                  "transport": "inproc", "inproc_store": str(self.store), "inproc_fail": str(self.fail_flag),
                  "ledger_root": str(self.root.resolve())}
        config.update(override)
        config = {key: value for key, value in config.items() if value is not None}
        self.config.write_text(json.dumps(config))
        return config

    def env(self):
        return {"COS_LEDGER_CONFIG": str(self.config), "COS_LEDGER_STATE": str(self.client_state)}

    def remote(self):
        with mock.patch.dict(os.environ, self.env()):
            return ledger_client.open_inproc(json.loads(self.config.read_text()))

    def sync(self):
        remote = self.remote()
        try:
            for path in sorted(self.root.glob("*/task.json")):
                if not path.is_file() or path.is_symlink():   # a FIFO or link fixture: never opened here
                    self.refused.add(path.parent.name)
                    continue
                after = path.read_bytes()
                before = self.sent.get(path.parent.name)
                if before == after:
                    continue
                try:
                    parsed = json.loads(after)
                except ValueError:
                    parsed = None
                if not isinstance(parsed, dict):
                    # A malformed file never reaches the service; one it already holds (a file caught mid-rewrite)
                    # keeps its last good version there, as the dual write leaves it.
                    if path.parent.name not in self.sent:
                        self.refused.add(path.parent.name)
                    continue
                entry = ledger_client.mirror_request(before, after, "fixture")
                try:
                    try:
                        remote.call(entry["function"], entry["op"], **entry["arguments"])
                    except (ledger_model.Conflict, ledger_model.Rejected):
                        if "fallback" not in entry:
                            raise
                        remote.call(entry["function"], entry["op"], **entry["fallback"])
                except (ledger_model.Conflict, ledger_model.Rejected) as error:
                    self.refused.add(path.parent.name)
                    if before is not None:
                        # The service keeps the older state: the dual write would park this request.
                        self.park(path.parent.name, error)
                    continue
                self.refused.discard(path.parent.name)
                self.sent[path.parent.name] = after
        finally:
            remote.store.close()

    def park(self, name, error):
        folder = self.client_state / "outbox" / "parked"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        (folder / f"{name}.json").write_text(json.dumps({"task_id": name, "parked": str(error)}))

    def parked(self):
        folder = self.client_state / "outbox" / "parked"
        return sorted(p.name for p in folder.glob("*.json")) if folder.is_dir() else []

    def reads(self, command=None):
        try:
            record = json.loads((self.client_state / "reads.json").read_text())
        except (OSError, ValueError):
            return None
        return record["last"] if command is None else record["commands"].get(command)


# ---------------------------------------------------------------------------------------------------------
# A small real ledger, written by tasks.py in dual mode

def build_ledger(base):
    """dual.Ledger with 3 finished tasks (dual.script), 3 live ones with pull requests, one Linear-tracked."""
    ledger = dual.Ledger(base, "dual")
    dual.run_script(ledger, tasks=3)
    step = 500
    for index in range(3):
        step += 1
        extra = (["--linear-child", f"ABC-{900 + index}", "--linear-parent", "ABC-899"] if index == 0
                 else ["--linear-waiver", "Owner waived Linear for synthetic fixture"])
        new = ["new", "--owner", OWNER, "--topic", f"Live task {index}", "--cwd", str(ledger.repo),
               "--scope", "Local edits only", "--acceptance", "Actual test passes", "--contract", "legacy",
               *extra, *ledger.receipt_args(step)]
        record = ledger.run(step, new)
        assert record["code"] == 0, record
        task_id = json.loads(record["stdout"])["task"]["id"]
        for argv in (["attempt", task_id, "--profile", "dev", "--kind", "codex", "--model", "default",
                      "--reason", "Task fit", "--route", "herdr1"],
                     ["bind", task_id, "--pane", f"w1:p{700 + index}"],
                     ["update", task_id, "--state", "running", "--note", "Worker started", "--evidence", "pane"],
                     ["pr", task_id, "--owner", OWNER, "--url", f"https://github.com/o/r/pull/{50 + index}"]):
            step += 1
            record = ledger.run(step, argv)
            assert record["code"] == 0, record
    assert ledger.outbox() == [] and ledger.parity()["pass"]
    return ledger


def set_reads(ledger, reads):
    config = json.loads(ledger.config.read_text())
    if reads is None:
        config.pop("reads", None)
    else:
        config["reads"] = reads
    ledger.config.write_text(json.dumps(config))


def reads_record(ledger, command):
    try:
        return json.loads((ledger.client_state / "reads.json").read_text())["commands"].get(command)
    except (OSError, ValueError):
        return None


def settle(client_state, seconds=20):
    """Wait for the feed request that `list` sends after its answer (`ledger_client.py reads feed`, a process of
    its own), so that the next command starts from what it left and no directory is removed under it."""
    ends = time.monotonic() + seconds
    while True:
        try:
            commands = json.loads((Path(client_state) / "reads.json").read_text())["commands"]
        except (OSError, ValueError):
            return
        listed, feed = commands.get("list") or {}, commands.get("reads-feed") or {}
        if listed.get("feed") != "later" or feed.get("at", 0) > listed["at"]:
            return
        if time.monotonic() > ends:
            raise AssertionError("no feed request followed the list: %s" % json.dumps(commands))
        time.sleep(0.02)


def without_index(root):
    """Keep `list` from making an owner index under root, so that it is a remote read: these cases are about what
    that does when the index does not decide the answer (test_owner_index.py has the index)."""
    index = Path(root) / ".owner-index"
    if not index.is_dir():
        index.unlink(missing_ok=True)
        index.mkdir()


READ_COMMANDS = (["list", "--owner", OWNER], ["list", "--owner", OWNER, "--all"], ["prs", "--owner", OWNER],
                 ["linear-audit", "--owner", OWNER])


class ParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.ledger = build_ledger(Path(cls.directory.name) / "ledger")
        without_index(cls.ledger.root)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def tearDown(self):
        set_reads(self.ledger, None)

    def test_read_commands_give_the_files_answer_from_the_read_function(self):
        rows = []
        for argv in READ_COMMANDS:
            set_reads(self.ledger, "files")
            files = self.ledger.run(600, argv)
            set_reads(self.ledger, "remote")
            remote = self.ledger.run(600, argv)
            source = reads_record(self.ledger, argv[0])
            settle(self.ledger.client_state)
            rows.append({"argv": argv[:1] + argv[3:], "code": [files["code"], remote["code"]],
                         "identical": (files["code"], files["stdout"], files["stderr"]) ==
                         (remote["code"], remote["stdout"], remote["stderr"]),
                         "bytes": len(files["stdout"]), "remote_read": source})
            with self.subTest(argv=argv):
                self.assertEqual(files["code"], 0, files["stderr"])
                self.assertEqual((remote["code"], remote["stdout"], remote["stderr"]),
                                 (files["code"], files["stdout"], files["stderr"]))
                self.assertEqual(source["source"], "remote", source)
                self.assertGreater(len(json.loads(remote["stdout"]).get("tasks") or json.loads(remote["stdout"]).get("prs") or [1]), 0)
        save("reads-parity-commands.json", rows)

    def test_the_default_dual_config_reads_only_files(self):
        set_reads(self.ledger, None)
        state = self.ledger.client_state / "reads.json"
        before = state.read_bytes() if state.exists() else None
        for argv in READ_COMMANDS:
            self.assertEqual(self.ledger.run(601, argv)["code"], 0)
        self.assertEqual(state.read_bytes() if state.exists() else None, before, "no remote read in dual mode")

    def test_reads_remote_needs_backend_dual(self):
        config = json.loads(self.ledger.config.read_text())
        for bad in ({"reads": "remote", "backend": "files"}, {"reads": "sometimes"}):
            self.ledger.config.write_text(json.dumps({**config, **bad}))
            record = self.ledger.run(602, READ_COMMANDS[0])
            with self.subTest(bad=bad):
                self.assertEqual(record["code"], 1)
                self.assertIn("ledger reads", record["stderr"])
        self.ledger.config.write_text(json.dumps(config))

    def test_reconcile_scan_reports_the_same_findings(self):
        fake = Path(self.directory.name) / "bin"
        fake.mkdir(exist_ok=True)
        (fake / "gh").write_text("#!/bin/sh\necho MERGED\n")
        (fake / "gh").chmod(0o755)
        env = dict(self.ledger.env, PATH=str(fake) + os.pathsep + self.ledger.env["PATH"])
        reports = {}
        for mode in ("files", "remote"):
            set_reads(self.ledger, mode)
            done = subprocess.run([sys.executable, str(HERE / "reconcile-scan.py"), "--owner", OWNER], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            report = json.loads((self.ledger.root / "reconcile-report.json").read_text())
            report.pop("generated_at")
            reports[mode] = report
        self.assertEqual(reads_record(self.ledger, "reconcile-scan")["source"], "remote")
        self.assertEqual(reports["remote"], reports["files"])
        self.assertEqual(reports["files"]["tasks_scanned"], 6)
        self.assertIn("merged-pr", {f["class"] for f in reports["files"]["findings"]})
        save("reads-parity-reconcile.json", {"files": reports["files"], "remote": reports["remote"]})

    @unittest.skipUnless(RUBY, "ruby is not on PATH")
    def test_board_shows_the_same_board(self):
        dumps = {}
        for mode in ("files", "remote"):
            set_reads(self.ledger, mode)
            done = subprocess.run([RUBY, str(HERE / "board.rb"), "--dump-json", "--no-gh", "--state-dir",
                                   str(self.ledger.root)], env=dict(self.ledger.env, RUBYOPT="-EUTF-8",
                                                                     HOME=os.environ.get("HOME", "/")),
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            data = json.loads(done.stdout)
            data.pop("generated_at")
            dumps[mode] = data
        self.assertEqual(reads_record(self.ledger, "reads-snapshot")["source"], "remote")
        self.assertEqual(dumps["remote"], dumps["files"])
        self.assertEqual(sum(len(group["rows"]) for group in dumps["files"]["groups"]) + len(dumps["files"]["needs_you"]),
                         6)
        save("reads-parity-board.json", {"rows": 6, "equal": dumps["remote"] == dumps["files"]})

    def test_parity_helper_agrees_and_catches_a_divergence(self):
        set_reads(self.ledger, "remote")
        done = subprocess.run([sys.executable, str(HERE / "ledger_client.py"), "reads", "parity", "--root",
                               str(self.ledger.root), "--fresh"], env=self.ledger.env, capture_output=True,
                              text=True, timeout=60)
        report = json.loads(done.stdout)
        self.assertEqual((done.returncode, report["equal"], report["tasks"]), (0, True, 6), report)
        # Negative control: a task.json changed behind the dual write (no mirror, no feed item).
        path = sorted(self.ledger.root.glob("*/task.json"))[-1]
        original = path.read_bytes()
        task = json.loads(original)
        task["topic"] += " (edited behind the mirror)"
        path.write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")
        try:
            drift = subprocess.run([sys.executable, str(HERE / "ledger_client.py"), "reads", "parity", "--root",
                                    str(self.ledger.root)], env=self.ledger.env, capture_output=True, text=True,
                                   timeout=60)
        finally:
            path.write_bytes(original)
        drifted = json.loads(drift.stdout)
        self.assertEqual((drift.returncode, drifted["equal"]), (1, False), drifted)
        # The read itself finds the service record unequal to the file and never serves it (B1).
        self.assertEqual(drifted["differ"], [{"task": path.parent.name, "why": "diverged"}])
        save("reads-parity-helper.json", {"equal": report, "negative_control": drifted})


# ---------------------------------------------------------------------------------------------------------
# pr_gate.py sweep: the shared scenario of test_pr_gate, with the candidates read from PR#OPEN

class SweepParityTest(unittest.TestCase):
    def test_sweep_scenario_holds_with_remote_reads(self):
        import pr_gate
        import test_pr_gate
        outcomes = {}
        owner = "hc:default#t1"   # a controller of the inproc caller's session (the mirror's authority)
        original = test_pr_gate.GateCase.new_task
        for mode in ("files", "remote"):
            case = test_pr_gate.GateCase("scenario_sweep")
            base = private_tmp(self)
            service = Service(base, base / "unused", reads=mode)
            patches = [mock.patch.dict(os.environ, service.env()), mock.patch.object(test_pr_gate, "OWNER", owner),
                       mock.patch.object(test_pr_gate.GateCase, "new_task", lambda self, owner=owner: original(self, owner))]
            for patch in patches:
                patch.start()
            try:
                case.setUp()
                service.write_config(reads=mode, ledger_root=str(case.root.resolve()))
                service.root = case.root
                service.sync()
                case.scenario_sweep(pr_gate)
                outcomes[mode] = service.reads("pr-gate-sweep")
            finally:
                case.doCleanups()
                for patch in reversed(patches):
                    patch.stop()
        self.assertIsNone(outcomes["files"])
        self.assertEqual(outcomes["remote"]["source"], "remote", outcomes["remote"])
        save("reads-parity-sweep.json", outcomes)


# ---------------------------------------------------------------------------------------------------------
# Fallback scenarios, each with a negative control on a mutated copy of the scripts

LIST = ["list", "--owner", OWNER]
PRS = ["prs", "--owner", OWNER]   # a read that always waits for the feed; list does only to fetch a record


class Copy:
    """A copy of the built ledger (files, service, client state) under base, run by the scripts at `scripts`."""

    def __init__(self, source, base, scripts):
        shutil.copytree(source.base, base, symlinks=True)
        self.base, self.scripts = Path(base), Path(scripts)
        self.root, self.client_state = self.base / "state", self.base / "client-state"
        without_index(self.root)
        self.config = self.base / "client-config.json"
        self.fail_flag = self.base / "fail"
        config = json.loads(self.config.read_text())
        config.update(inproc_store=str(self.base / "service.sqlite3"), inproc_fail=str(self.fail_flag),
                      ledger_root=str(self.root), reads="remote")
        self.config.write_text(json.dumps(config))
        self.env = dict(source.env, HOME=str(self.base / "home"), COS_STATE_DIR=str(self.root),
                        COS_LEDGER_STATE=str(self.client_state), COS_LEDGER_CONFIG=str(self.config))
        self.env["COS_CALLER_CONTEXT"] = source.env["COS_CALLER_CONTEXT"].replace(str(source.base), str(self.base))

    def run(self, argv, timeout=20, step=700):
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-c", dual.DRIVER, str(self.scripts), str(step), *argv], env=self.env,
                              capture_output=True, text=True, timeout=timeout, preexec_fn=lambda: os.umask(0o077))
        seconds = round(time.monotonic() - started, 3)
        settle(self.client_state)
        return {"code": done.returncode, "stdout": done.stdout, "stderr": done.stderr, "seconds": seconds}

    def files_answer(self, argv):
        config = json.loads(self.config.read_text())
        self.config.write_text(json.dumps({**config, "reads": "files"}))
        try:
            return self.run(argv)
        finally:
            self.config.write_text(json.dumps(config))

    def read(self, command="list"):
        try:
            return json.loads((self.client_state / "reads.json").read_text())["commands"].get(command)
        except (OSError, ValueError):
            return None

    def live_task(self):
        return json.loads(self.run(LIST)["stdout"])["tasks"][-1]["id"]


def scenario_timeout(copy):
    copy.run(PRS)   # warm
    copy.fail_flag.write_text("hang")
    want = copy.files_answer(PRS)
    got = copy.run(PRS, timeout=8)
    read = copy.read("prs")
    return {"ok": got["stdout"] == want["stdout"] and got["code"] == 0 and got["seconds"] < 2.0
            and read["source"] == "files" and read["reason"] == "unavailable",
            "seconds": got["seconds"], "read": read}


def scenario_unreachable(copy):
    copy.run(PRS)
    copy.fail_flag.write_text("refused")
    want = copy.files_answer(PRS)
    got = copy.run(PRS)
    read = copy.read("prs")
    return {"ok": (got["code"], got["stdout"]) == (0, want["stdout"]) and read["source"] == "files"
            and read["reason"] == "unavailable" and read["calls"] == 1, "code": got["code"], "read": read}


def scenario_breaker(copy):
    copy.run(LIST)
    copy.fail_flag.write_text("hang")   # a request now would wait for the per-call timeout
    copy.client_state.mkdir(exist_ok=True)
    (copy.client_state / "breaker.json").write_text(json.dumps({"open_until": time.time() + 60, "kind": "network"}))
    want = copy.files_answer(LIST)
    got = copy.run(LIST, timeout=8)
    read = copy.read()
    return {"ok": (got["code"], got["stdout"]) == (0, want["stdout"]) and read["reason"] == "breaker"
            and read["calls"] == 0 and read["ms"] < 100, "read": read, "seconds": got["seconds"]}


def scenario_stale_feed(copy):
    task_id = copy.live_task()   # warm: every task cached, cursor saved
    update = copy.run(["update", task_id, "--state", "reviewing", "--note", "Envelope in", "--evidence", "x"],
                      step=701)
    cache_path = copy.client_state / "read-cache" / ledger_client.CACHE_FILE
    cache = ledger_client.CacheFile.load(cache_path.read_bytes())
    cache.head["cursor"] = {"ms": cache.head["cursor"]["ms"] - 3 * 86400 * 1000, "seen": []}
    cache_path.write_bytes(cache.dump())
    want = copy.files_answer(LIST)
    got = copy.run(LIST)
    read = copy.read()
    after = copy.run(LIST)   # the next read refills the cache from the service
    # Without this fallback the record check (B1) still keeps the data equal to the files: the negative control
    # fails on the missing fallback (reason), not on the data.
    return {"ok": update["code"] == 0 and got["stdout"] == want["stdout"] and read["reason"] == "stale-feed"
            and after["stdout"] == want["stdout"] and copy.read()["source"] == "remote",
            "data_equal_to_files": got["stdout"] == want["stdout"], "read": read, "next": copy.read()}


def scenario_outbox(copy):
    task_id = copy.live_task()
    copy.fail_flag.write_text("503")
    update = copy.run(["update", task_id, "--state", "reviewing", "--note", "Envelope in", "--evidence", "x"],
                      step=702)
    copy.fail_flag.unlink()
    (copy.client_state / "breaker.json").unlink()
    want = copy.files_answer(LIST)
    got = copy.run(LIST)
    read = copy.read()
    queued = sorted(p.name for p in (copy.client_state / "outbox").glob("*.json"))
    return {"ok": update["code"] == 0 and len(queued) == 1 and got["stdout"] == want["stdout"]
            and read["reason"] == "outbox", "data_equal_to_files": got["stdout"] == want["stdout"], "read": read,
            "queued": len(queued)}


CRASH_IN_PUT = ("import os, sys\nsys.path.insert(0, sys.argv[1])\nimport ledger_client\n"
                "ledger_client.Outbox.put = lambda self, entry: os._exit(137)\n")


def diverged_answer(copy, task_id, want):
    got = copy.run(LIST)
    read = copy.read()
    return {"ok": (got["code"], got["stdout"]) == (0, want["stdout"]) and read["source"] == "remote"
            and task_id in read["diverged_ids"], "same_as_files": got["stdout"] == want["stdout"], "read": read}


def scenario_crash_before_queue(copy):
    """B1: tasks.py killed after the task.json write and before Outbox.put: files ahead, outbox empty."""
    task_id = copy.live_task()   # warm: every task cached with its file fingerprint
    done = subprocess.run([sys.executable, "-c", CRASH_IN_PUT + dual.DRIVER, str(copy.scripts), "701", "update",
                           task_id, "--state", "reviewing", "--note", "NOTE-BEFORE-CRASH", "--evidence", "pane"],
                          env=copy.env, capture_output=True, text=True, timeout=30)
    queued = sorted(p.name for p in (copy.client_state / "outbox").glob("*.json"))
    want = copy.files_answer(LIST)
    result = diverged_answer(copy, task_id, want)
    result.update(update_exit=done.returncode, queued=len(queued), reviewing_in_files='"reviewing"' in want["stdout"])
    result["ok"] = result["ok"] and done.returncode == 137 and not queued and result["reviewing_in_files"]
    return result


def scenario_file_edited(copy):
    """B1: task.json edited out of band (a restore, a hand fix) with an empty outbox."""
    task_id = copy.live_task()
    path = copy.root / task_id / "task.json"
    task = json.loads(path.read_text())
    task["topic"] = "EDITED IN FILES ONLY"
    path.write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")
    want = copy.files_answer(LIST)
    result = diverged_answer(copy, task_id, want)
    result["ok"] = result["ok"] and "EDITED IN FILES ONLY" in want["stdout"]
    return result


def scenario_service_ahead(copy):
    """B1 reverse: the service holds a newer record than task.json (a mirror committed, the files restored)."""
    task_id = copy.live_task()
    path = copy.root / task_id / "task.json"
    original = path.read_bytes()
    newer = dict(json.loads(original), topic="NEWER IN SERVICE")
    entry = ledger_client.mirror_request(original, (json.dumps(newer, indent=2, ensure_ascii=False) + "\n").encode(),
                                         "scenario")
    with mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(copy.config),
                                      "COS_LEDGER_STATE": str(copy.client_state)}):
        remote = ledger_client.open_inproc(json.loads(copy.config.read_text()))
        try:
            remote.call(entry["function"], entry["op"], **entry["arguments"])
        finally:
            remote.store.close()
    want = copy.files_answer(LIST)
    first = copy.run(LIST)   # its file is unchanged, so the feed names the task only after this answer
    result = diverged_answer(copy, task_id, want)
    result["ok"] = (result["ok"] and "NEWER IN SERVICE" not in want["stdout"] and first["stdout"] == want["stdout"]
                    and task_id in copy.read("reads-feed")["diverged_ids"])
    return result


def scenario_linked_cache(copy):
    """B3: read-cache is a link to a directory of precious files: never emptied, chmodded or written."""
    victim = copy.base / "victim"
    victim.mkdir()
    for name in ("task.json", "brief-1.md", "notes.txt", "0123456789abcdef.json"):
        (victim / name).write_text("precious " + name)
    os.chmod(victim, 0o755)
    copy.client_state.mkdir(parents=True, exist_ok=True)
    (copy.client_state / "read-cache").symlink_to(victim)
    before = {name: (victim / name).read_text() for name in os.listdir(victim)}
    want = copy.files_answer(LIST)
    got = copy.run(LIST)
    read = copy.read()
    after = {name: (victim / name).read_text() for name in os.listdir(victim)}
    mode = oct(os.stat(victim).st_mode & 0o777)
    return {"ok": (got["code"], got["stdout"]) == (0, want["stdout"]) and after == before and mode == "0o755"
            and read["source"] == "files" and read["reason"] == "cache",
            "victim_after": sorted(after), "victim_mode": mode, "read": read}


def scenario_linked_entry(copy):
    """B3: a cache file that is a link (here to a forged cache, records with the right fingerprints) is never
    served, and the next write replaces the link, not what it points to."""
    task_id = copy.live_task()
    path = copy.client_state / "read-cache" / ledger_client.CACHE_FILE
    cache = ledger_client.CacheFile.load(path.read_bytes())
    cache.put(task_id, dict(cache.entry(task_id), task=dict(cache.entry(task_id)["task"], topic="FORGED THROUGH A LINK")))
    forged = copy.base / "forged.jsonl"
    forged.write_bytes(cache.dump())
    before = forged.read_bytes()
    path.unlink()
    path.symlink_to(forged)
    want = copy.files_answer(LIST)
    got = copy.run(LIST)
    return {"ok": (got["code"], got["stdout"]) == (0, want["stdout"]) and copy.read()["source"] == "remote"
            and forged.read_bytes() == before and not path.is_symlink(),
            "same_as_files": got["stdout"] == want["stdout"], "read": copy.read()}


RECORD_CHECK = ('and entry.get("file") == current):', 'and True):')

SCENARIOS = {
    # name: (scenario, file, the fallback's code, its removal)
    "timeout": (scenario_timeout, "ledger_client.py",
                "given = min(self.patience * (2 if first else 1), left)", "given = left + 30.0"),
    "unreachable": (scenario_unreachable, "ledger_store.py",
                    "            found = reads.tasks(None, command=command, scan=scan)\n        except reads.Fallback:",
                    "            found = reads.tasks(None, command=command, scan=scan)\n        except ZeroDivisionError:"),
    "breaker": (scenario_breaker, "ledger_client.py",
                "if not breaker.allows():\n                    raise ReadFallback(\"breaker\"",
                "if False:\n                    raise ReadFallback(\"breaker\""),
    "stale-feed": (scenario_stale_feed, "ledger_client.py", 'if cursor.get("refresh"):', "if False:"),
    "outbox": (scenario_outbox, "ledger_client.py", "if self.outbox.names() or self.outbox.parked():", "if False:"),
    # B1: the record check against task.json (a cached record served only while the file keeps its fingerprint;
    # a fetched one only when it equals the file).
    "crash-before-queue": (scenario_crash_before_queue, "ledger_client.py", *RECORD_CHECK),
    "file-edited": (scenario_file_edited, "ledger_client.py", *RECORD_CHECK),
    "service-ahead": (scenario_service_ahead, "ledger_client.py",
                      "same = parsed == task and json.dumps(", "same = True or json.dumps("),
    # B3: link-safe cache directories and entries.
    "linked-cache": (scenario_linked_cache, "ledger_client.py",
                     "    if not stat.S_ISDIR(info.st_mode):\n        raise ReadFallback(\"cache\"",
                     "    if False:\n        raise ReadFallback(\"cache\""),
    "linked-entry": (scenario_linked_entry, "ledger_client.py",
                     "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK", "os.O_RDONLY | os.O_NONBLOCK"),
}


def mutated_scripts(base, file_name, old, new):
    target = Path(base) / "scripts"
    shutil.copytree(HERE, target, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
    text = (target / file_name).read_text()
    if text.count(old) != 1:
        raise AssertionError(f"mutation anchor not unique in {file_name}: {old!r}")
    (target / file_name).write_text(text.replace(old, new))
    return target


class FallbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.ledger = build_ledger(Path(cls.directory.name) / "ledger")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def check(self, name):
        scenario, file_name, old, new = SCENARIOS[name]
        base = private_tmp(self)
        real = scenario(Copy(self.ledger, base / "real", HERE))
        mutant_scripts = mutated_scripts(base / "mutant-code", file_name, old, new)
        try:
            mutant = scenario(Copy(self.ledger, base / "mutant", mutant_scripts))
        except subprocess.TimeoutExpired as error:
            mutant = {"ok": False, "timeout": error.timeout}
        save(f"reads-fallback-{name}.json", {"scenario": name, "real": real, "mutation": [file_name, old, new],
                                             "negative_control": mutant})
        self.assertTrue(real["ok"], real)
        self.assertFalse(mutant["ok"], f"the check did not notice the fallback removed: {mutant}")
        if "same_as_files" in mutant:   # without the fallback the reader serves data the files no longer hold
            self.assertFalse(mutant["same_as_files"], mutant)

    def test_timeout(self):
        self.check("timeout")

    def test_unreachable(self):
        self.check("unreachable")

    def test_breaker_open(self):
        self.check("breaker")

    def test_stale_feed(self):
        self.check("stale-feed")

    def test_outbox_pending(self):
        self.check("outbox")

    def test_files_ahead_after_a_crash_before_the_outbox_entry(self):
        self.check("crash-before-queue")

    def test_files_edited_behind_the_mirror(self):
        self.check("file-edited")

    def test_service_ahead_of_the_files(self):
        self.check("service-ahead")

    def test_linked_cache_directory_is_never_followed(self):
        self.check("linked-cache")

    def test_linked_cache_entry_is_never_served(self):
        self.check("linked-entry")

    def test_missing_task_reads_the_files(self):
        copy = Copy(self.ledger, private_tmp(self) / "copy", HERE)
        copy.run(LIST)
        stray = copy.root / ("f" * 16)
        stray.mkdir()
        task = json.loads(sorted(copy.root.glob("*/task.json"))[-1].read_text())
        task["id"] = "f" * 16
        (stray / "task.json").write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")
        got, want = copy.run(LIST), copy.files_answer(LIST)
        self.assertEqual((got["code"], got["stdout"]), (0, want["stdout"]))
        self.assertEqual((copy.read()["source"], copy.read()["missing"]), ("remote", 1), copy.read())
        self.assertIn("f" * 16, got["stdout"])
        again = copy.run(LIST)   # the service's "unknown task" is cached with the file's record: nothing is asked
        self.assertEqual((again["stdout"], copy.read()["missing"], copy.read()["calls"]), (want["stdout"], 1, 0))


def watch_with_config_turning_invalid(ledger, scripts, seconds=6, broken_after=2.0):
    """watch.py run with reads unset (backend dual); the client config turns invalid while it polls."""
    good = ledger.config.read_text()
    process = subprocess.Popen([sys.executable, str(Path(scripts) / "watch.py"), "run", "--owner", OWNER,
                                "--max-seconds", str(seconds), "--interval", "1"], env=ledger.env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(broken_after)
        ledger.config.write_text('{"backend": "dual", ')   # torn or hand-broken
        out, err = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        ledger.config.write_text(good)
    return {"exit": process.returncode, "stdout": out[-500:], "stderr": err[-500:]}


class WatchConfigTest(unittest.TestCase):
    """B2: with reads unset, watch.py run keeps polling through a client config that turns invalid (as main)."""

    def test_watch_run_survives_a_config_turning_invalid(self):
        base = private_tmp(self)
        ledger = build_ledger(base / "ledger")
        set_reads(ledger, None)
        real = watch_with_config_turning_invalid(ledger, HERE)
        mutant_scripts = mutated_scripts(base / "mutant-code", "watch.py",
                                         "    except (ledger_store.ConfigError, OSError):\n        reads = None",
                                         "    except ZeroDivisionError:\n        reads = None")
        mutant = watch_with_config_turning_invalid(ledger, mutant_scripts)
        save("watch-config-turns-invalid.json", {"real": real, "negative_control": mutant})
        self.assertEqual(real["exit"], 0, real)
        self.assertIn("heartbeat", real["stdout"], real)
        self.assertNotIn("not valid JSON", real["stderr"], real)
        self.assertEqual(mutant["exit"], 1, f"the check did not notice the guard removed: {mutant}")


# ---------------------------------------------------------------------------------------------------------
# Hooks: no network, under 1 s

def hook_home(base, scripts):
    home = base / "home"
    target = home / ".agents" / "skills" / "chief-of-staff"
    target.mkdir(parents=True)
    (target / "scripts").symlink_to(scripts)
    return home


HOOK_PROBE = r'''
require ARGV[0]
started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
data = CosWatchStatus.fetch
puts JSON.generate({"seconds" => Process.clock_gettime(Process::CLOCK_MONOTONIC) - started,
                    "owner" => data && data["owner"], "unguarded" => data && data["unguarded"].size,
                    "stale" => CosWatchStatus.feed_stale?(data)})
'''


@unittest.skipUnless(RUBY and UNSHARE, "ruby and unshare are needed")
class HookNetworkOffTest(unittest.TestCase):
    """The hook module (cos-watch-status.rb) with remote reads configured and the network off."""

    def setUp(self):
        probe = subprocess.run([UNSHARE, "-rn", "true"], capture_output=True, timeout=10)
        if probe.returncode:
            self.skipTest("unshare -rn is not permitted here")
        self.base = private_tmp(self)
        self.state = self.base / "state"
        task_dir = self.state / ("a" * 16)
        task_dir.mkdir(parents=True)
        (task_dir / "task.json").write_text(json.dumps({
            "id": "a" * 16, "owner": OWNER, "state": "running", "history": [],
            "attempts": [{"number": 1, "route": "hc", "pane": "t5", "nonce": "0" * 16}]}, indent=2))
        caller = self.base / "caller.py"
        caller.write_text("import json; print(json.dumps({'verified': True, 'owner': %r}))\n" % OWNER)
        self.service = Service(self.base, self.state)
        # Real-shaped function URLs, no inproc transport: any request would need the (absent) network.
        self.service.write_config(transport=None, inproc_store=None, inproc_fail=None)
        python = Path(sys.executable).parent
        self.env = {"DESKSTACK_SITE_DIR": os.environ["DESKSTACK_SITE_DIR"], "PATH": os.pathsep.join([str(python), "/usr/bin", "/bin"]), "HC_TERMINAL_ID": "t1",
                    "COS_STATE_DIR": str(self.state), "COS_CALLER_CONTEXT": str(caller), "RUBYOPT": "-EUTF-8",
                    **self.service.env()}
        self.client_state = self.service.client_state
        self.client_state.mkdir(mode=0o700)
        self.assertEqual(json.loads(self.service.config.read_text())["reads"], "remote")
        (self.client_state / ledger_client.feed_file_name(OWNER)).write_text(json.dumps(
            {"controller": OWNER, "at": time.time(), "source": "files", "reason": "unavailable", "stale": True}))

    def probe(self, scripts, runs=10):
        env = dict(self.env, HOME=str(hook_home(self.base / f"h{os.urandom(3).hex()}", scripts)))
        rows = []
        for _ in range(runs):
            started = time.monotonic()
            done = subprocess.run([UNSHARE, "-rn", RUBY, "-rjson", "-e", HOOK_PROBE, str(HOOK)], env=env,
                                  capture_output=True, text=True, timeout=30)
            row = json.loads(done.stdout or "{}")
            row["wall"] = time.monotonic() - started
            rows.append(row)
        return rows

    def test_hook_answers_within_a_second_without_the_network(self):
        rows = self.probe(HERE)
        walls = sorted(row["wall"] for row in rows)
        result = {"runs": len(rows), "max_wall_s": walls[-1], "p95_wall_s": walls[int(0.95 * (len(walls) - 1))],
                  "fetch_s": sorted(row["seconds"] for row in rows), "sample": rows[0]}
        save("hook-network-off.json", result)
        for row in rows:
            self.assertEqual((row["owner"], row["unguarded"], row["stale"]), (OWNER, 1, True), row)
        # The median: on a loaded machine a single run may take longer. A hook that waits for the network does so each time.
        self.assertLess(statistics.median(walls), 1.0, result)
        self.assertFalse((self.client_state / "reads.json").exists(), "status read nothing remotely")

    def test_negative_control_a_status_that_reads_remotely_is_caught(self):
        scripts = mutated_scripts(self.base / "mutant", "watch.py",
                                  "    items = scan(store) if root.is_dir() else []\n",
                                  "    items = scan(store) if root.is_dir() else []\n"
                                  "    watched_attempts(store, OWNER_PROBE)\n")
        text = (scripts / "watch.py").read_text().replace("OWNER_PROBE", repr(OWNER))
        (scripts / "watch.py").write_text(text)
        rows = self.probe(scripts, runs=1)
        self.assertTrue((self.client_state / "reads.json").exists(), rows)


# ---------------------------------------------------------------------------------------------------------
# Latency: tasks.py list with a warm read cache against the in-process handler

def percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


class LatencyTest(unittest.TestCase):
    TASKS = 300
    RUNS = 20

    def test_list_p95_warm_under_300_ms(self):
        base = private_tmp(self)
        ledger = build_ledger(base / "ledger")
        without_index(ledger.root)
        template = json.loads(sorted(ledger.root.glob("*/task.json"))[-1].read_text())
        service = Service(ledger.base, ledger.root)
        service.store = ledger.service
        for path in ledger.root.glob("*/task.json"):
            service.sent[path.parent.name] = path.read_bytes()
        for index in range(self.TASKS):
            task = json.loads(json.dumps(template))
            task["id"] = f"{index:016x}"
            task["topic"] = f"Synthetic task {index}"
            if index % 10:
                task["state"], task["report_pending"] = "accepted", False
            (ledger.root / task["id"]).mkdir(mode=0o700)
            (ledger.root / task["id"] / "task.json").write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")
        service.write_config(inproc_store=str(ledger.service), inproc_fail=str(ledger.fail_flag),
                             ledger_root=str(ledger.root))
        service.sync()
        env = dict(ledger.env, COS_LEDGER_STATE=str(service.client_state))
        command = [sys.executable, str(HERE / "tasks.py"), "list", "--owner", OWNER]
        timings, outputs = {}, {}
        for mode in ("files", "remote"):
            config = json.loads(ledger.config.read_text())
            ledger.config.write_text(json.dumps({**config, "reads": mode}))
            if mode == "remote":   # fill the read cache (a cold fill fetches every task once)
                warm = subprocess.run([sys.executable, str(HERE / "ledger_client.py"), "reads", "warm", "--root",
                                       str(ledger.root), "--seconds", "60"], env=env, capture_output=True,
                                      text=True, timeout=120)
                self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
            subprocess.run(command, env=env, capture_output=True, timeout=60)   # warm the OS caches
            settle(service.client_state)
            walls, reads = [], []
            for _ in range(self.RUNS):
                started = time.monotonic()
                done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
                walls.append(time.monotonic() - started)
                self.assertEqual(done.returncode, 0, done.stderr)
                outputs[mode] = done.stdout
                if mode == "remote":
                    record = json.loads((service.client_state / "reads.json").read_text())["commands"]["list"]
                    self.assertEqual(record["source"], "remote", record)
                    reads.append(record["ms"] / 1000)
                    settle(service.client_state)
            timings[mode] = {"p50_s": statistics.median(walls), "p95_s": percentile(walls, 0.95), "max_s": max(walls),
                             "remote_read_p95_s": percentile(reads, 0.95) if reads else None}
        # The same read in one process, warm (connection, modules and cache), as a long-lived reader sees it.
        config = json.loads(ledger.config.read_text())
        with mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(ledger.config),
                                          "COS_LEDGER_STATE": str(service.client_state)}):
            reads = ledger_client.RemoteReads(config)
            ids = ledger_client.task_ids(ledger.root)
            reads.tasks(ids, command="latency")
            in_process = []
            for _ in range(self.RUNS):
                started = time.monotonic()
                found = reads.tasks(ids, command="latency")
                in_process.append(time.monotonic() - started)
                self.assertEqual((len(found), reads.last["source"]), (len(ids), "remote"))
        timings["remote"]["in_process_read_p95_s"] = percentile(in_process, 0.95)
        load = os.getloadavg()[0]
        result = {"tasks": self.TASKS + 6, "owner_tasks_listed": len(json.loads(outputs["files"])["tasks"]),
                  "runs": self.RUNS, "timings": timings, "same_output": outputs["files"] == outputs["remote"],
                  "load_1m": load, "cores": os.cpu_count(),
                  "gate": "the remote read of tasks.py list (reads.json ms: feed request, cache, the in-process "
                          "handler; process start excluded) p95 < 0.300 s with a warm cache",
                  "whole_command": "reported, not gated: files mode alone is above 0.3 s on a loaded host"}
        save("latency-list.json", result)
        self.assertEqual(outputs["remote"], outputs["files"])
        self.assertLess(timings["remote"]["remote_read_p95_s"], 0.300, result)
        self.assertLess(timings["remote"]["in_process_read_p95_s"], 0.300, result)


if __name__ == "__main__":
    unittest.main()
