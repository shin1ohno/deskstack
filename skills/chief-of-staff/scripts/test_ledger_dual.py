"""Dual write (ledger design section 13, M6) through tasks.py against the in-process handler.

Every command is a real `tasks.py` process. In dual mode its client config selects the remote-inproc transport
(ledger_client.open_inproc): SigV4-signed requests answered in process by lambda_handler over a SQLite store.
The cases check:

- C3 parity (ledger_conservation.c3_projection: the service projection of every task equals its task.json)
  after each of more than 100 scripted commands;
- chaos: the function fails for a stretch of commands, the outbox holds their writes, `ledger_client.py
  drain` sends them, and parity holds again; a hanging function costs a command at most the 2 s budget;
- the commands' stdout, stderr and exit codes, and the task.json bytes, are identical in files and dual mode.

The commands run with a deterministic clock and id source (DRIVER), so two runs of the same script can be
compared byte for byte. Set COS_LEDGER_EVIDENCE=<dir> to keep each run's per-command record there.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_conservation  # noqa: E402
from item_store import SqliteItemStore  # noqa: E402
from test_quota import fixture_caller  # noqa: E402

OWNER = "/socket#w1:p1"
URLS = {name: "https://" + name[0] * 32 + ".lambda-url.ap-northeast-1.on.aws/" for name in ("control", "read", "work")}
ROLES = {name: f"arn:aws:iam::123456789012:role/cos-ledger-{name}" for name in ("controller", "reader", "worker")}
DRIVER = r'''
import hashlib, itertools, sys, uuid
from datetime import datetime, timedelta, timezone
sys.path.insert(0, sys.argv[1])
step = int(sys.argv[2])
import tasks
counter = itertools.count()
tasks.uuid.uuid4 = lambda: uuid.UUID(hashlib.sha256(f"u:{step}:{next(counter)}".encode()).hexdigest()[:32])
tasks.secrets.token_hex = lambda n=32: hashlib.sha256(f"t:{step}:{next(counter)}".encode()).hexdigest()[:2 * n]
BASE = datetime(2026, 12, 10, tzinfo=timezone.utc) + timedelta(seconds=7 * step)
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return BASE.astimezone(tz) if tz is not None else BASE.astimezone().replace(tzinfo=None)
tasks.datetime = Clock
sys.exit(tasks.main(sys.argv[3:]))
'''


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def evidence_dir():
    value = os.environ.get("COS_LEDGER_EVIDENCE")
    if not value:
        return None
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


class Ledger:
    """One temporary ledger, its controller fixture and (in dual mode) the client config and service store."""

    def __init__(self, base, mode):
        os.umask(0o077)   # tasks.py refuses evidence under group/world-writable ancestors (umask 002 hosts)
        self.base, self.mode = Path(base), mode
        self.root = self.base / "state"
        self.home = self.base / "home"
        self.repo = self.home / "Projects" / "repo"
        self.service = self.base / "service.sqlite3"
        self.fail_flag = self.base / "fail"
        self.client_state = self.base / "client-state"
        self.config = self.base / "client-config.json"
        self.repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        trust = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(self.repo))
        for path in (self.home / ".codex/config.toml", self.home / ".agents/codex-homes/dev/config.toml"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(trust)
        self.env = {"DESKSTACK_SITE_DIR": os.environ["DESKSTACK_SITE_DIR"], "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home),
                    "COS_STATE_DIR": str(self.root), "COS_LEDGER_STATE": str(self.client_state),
                    "COS_CALLER_CONTEXT": fixture_caller(str(self.base), OWNER),
                    "COS_LEDGER_CONFIG": str(self.config), "PYTHONDONTWRITEBYTECODE": "1"}
        config = {"schema": 1, "boundary": "personal", "backend": mode, "region": "ap-northeast-1", "urls": URLS,
                  "roles": ROLES, "source_profile": "test", "session_name": "lab-dev", "transport": "inproc",
                  "inproc_store": str(self.service), "inproc_fail": str(self.fail_flag),
                  "ledger_root": str(self.root)}
        self.config.write_text(json.dumps(config))

    def receipt_args(self, step):
        """legacy_new_args (test_quota) with a deterministic receipt, so both modes write the same bytes."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        ident = hashlib.sha256(f"receipt:{step}".encode()).hexdigest()[:32]
        source = self.root / f"fixture-brief-{ident}.txt"
        source.write_text("synthetic fixture request: " + ident)
        receipt = self.root / f"fixture-request-{ident}.json"
        receipt.write_text(json.dumps({
            "schema": "owner-request-v1", "controller_owner": OWNER, "request_key": ident, "action_id": ident,
            "source_kind": "controller-brief", "source_path": str(source),
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "source_locator": "whole-file"}))
        return ["--quota-policy", "legacy", "--legacy-reason", "synthetic fixture", "--owner-request-ref",
                str(receipt), "--action-id", ident, "--workspace-mode", "no_repository"]

    def run(self, step, argv):
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-c", DRIVER, str(HERE), str(step), *argv], env=self.env,
                              capture_output=True, text=True, timeout=60, preexec_fn=lambda: os.umask(0o077))
        return {"step": step, "argv": argv[:2], "code": done.returncode, "stdout": done.stdout,
                "stderr": done.stderr, "seconds": round(time.monotonic() - started, 3)}

    def parity(self):
        """C3 of ledger_conservation against the service store: every task's projection equals its file."""
        frozen = ledger_conservation.frozen_tasks(self.root) if self.root.is_dir() else {}
        store = SqliteItemStore(str(self.service))
        try:
            return ledger_conservation.c3_projection(frozen, store)
        finally:
            store.close()

    def outbox(self):
        folder = self.client_state / "outbox"
        return sorted(p.name for p in folder.glob("*.json")) if folder.is_dir() else []

    def parked(self):
        folder = self.client_state / "outbox" / "parked"
        return sorted(p.name for p in folder.glob("*.json")) if folder.is_dir() else []

    def drain(self):
        done = subprocess.run([sys.executable, str(HERE / "ledger_client.py"), "drain"], env=self.env,
                              capture_output=True, text=True, timeout=120)
        return done.returncode, done.stdout, done.stderr


def script(ledger, tasks=11):
    """(step, argv) of a scripted controller session: 11 tasks through their lifecycles, with refused
    commands (exit 1) and a journal line in between. Task ids come from the `new` outputs."""
    step = 0
    for index in range(tasks):
        step += 1
        new = ["new", "--owner", OWNER, "--topic", f"Scripted task {index}", "--cwd", str(ledger.repo),
               "--scope", "Local edits only", "--acceptance", "Actual test passes", "--contract", "legacy",
               "--linear-waiver", "Owner waived Linear for synthetic fixture", *ledger.receipt_args(step)]
        task_id = yield step, new
        if index % 4 == 3:   # cancelled before any attempt
            for argv in (["update", task_id, "--state", "accepted", "--note", "Not reviewed"],
                         ["update", task_id, "--state", "cancelled", "--note", "Owner withdrew"],
                         ["reported", task_id, "--note", "Cancelled as asked"],
                         ["journal", "--owner", OWNER, "--text", f"task {index} cancelled"]):
                step += 1
                yield step, argv
            continue
        url = f"https://github.com/o/r/pull/{index + 1}"
        for argv in (["attempt", task_id, "--profile", "dev", "--kind", "codex", "--model", "default",
                      "--reason", "Task fit", "--route", "herdr1"],
                     ["bind", task_id, "--pane", f"w1:p{100 + index}"],
                     ["update", task_id, "--state", "running", "--note", "Worker started", "--evidence", "pane output"],
                     ["pr", task_id, "--owner", OWNER, "--url", url],
                     ["update", task_id, "--state", "accepted", "--note", "Too early", "--evidence", "x"],
                     ["update", task_id, "--state", "reviewing", "--note", "Envelope in", "--evidence", "envelope"],
                     ["merged", task_id, "--owner", OWNER, "--url", url, "--sha", f"{index:x}" * 40],
                     ["update", task_id, "--state", "accepted", "--note", "Verified", "--evidence", "suite log"],
                     ["reported", task_id, "--note", "Verified result delivered"],
                     ["journal", "--owner", OWNER, "--text", f"task {index} delivered"]):
            step += 1
            yield step, argv


def run_script(ledger, after_each=None, tasks=11):
    records = []
    steps = script(ledger, tasks)
    task_id = None
    try:
        step, argv = next(steps)
        while True:
            record = ledger.run(step, argv)
            if after_each:
                after_each(record)
            records.append(record)
            if argv[0] == "new":
                task_id = json.loads(record["stdout"])["task"]["id"] if record["code"] == 0 else None
            step, argv = steps.send(task_id if argv[0] == "new" else None)
    except StopIteration:
        pass
    return records


def save(name, records):
    folder = evidence_dir()
    if folder is not None:
        with open(folder / name, "w", encoding="utf-8") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


class DualParityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def test_the_service_equals_the_files_after_every_command(self):
        ledger = Ledger(self.base / "dual", "dual")

        def check(record):
            record["parity"] = ledger.parity()
            record["outbox"], record["parked"] = len(ledger.outbox()), len(ledger.parked())

        records = run_script(ledger, check)
        save("dual-parity.jsonl", records)
        self.assertGreaterEqual(len(records), 100)
        self.assertGreater(sum(r["code"] == 1 for r in records), 5, "the script includes refused commands")
        for record in records:
            with self.subTest(step=record["step"], argv=record["argv"]):
                self.assertTrue(record["parity"]["pass"], record["parity"])
                self.assertEqual((record["outbox"], record["parked"]), (0, 0))
        self.assertEqual(records[-1]["parity"]["tasks"], 11)
        self.assertEqual(records[-1]["parity"]["render_byte_equal"], 11)

    def test_a_failing_function_queues_then_drain_restores_parity(self):
        ledger = Ledger(self.base / "chaos", "dual")
        failing = range(20, 70)

        def chaos(record):
            # The function fails (503, then refused connections, then 500) from step 20 to step 69.
            if record["step"] + 1 in failing:
                ledger.fail_flag.write_text(("503", "refused", "500")[(record["step"] + 1) // 20 % 3])
            elif ledger.fail_flag.exists():
                ledger.fail_flag.unlink()
            record["outbox"] = len(ledger.outbox())
            record["parity"] = ledger.parity()["pass"]

        ledger.fail_flag.write_text("503") if 1 in failing else None
        records = run_script(ledger, chaos)
        save("dual-chaos.jsonl", records)
        self.assertGreaterEqual(len(records), 100)
        self.assertTrue(all(r["code"] in (0, 1) for r in records))
        self.assertTrue(any(r["outbox"] > 10 for r in records), "writes queued while the function failed")
        self.assertFalse(all(r["parity"] for r in records), "the outage was visible as a parity gap")
        self.assertFalse(ledger.fail_flag.exists())
        code, stdout, stderr = ledger.drain()
        save("dual-chaos-drain.jsonl", [{"code": code, "stdout": stdout, "stderr": stderr,
                                         "outbox_after": len(ledger.outbox()), "parked": len(ledger.parked()),
                                         "parity": ledger.parity()}])
        self.assertEqual(code, 0, stderr)
        self.assertEqual((ledger.outbox(), ledger.parked()), ([], []))
        parity = ledger.parity()
        self.assertTrue(parity["pass"], parity)
        self.assertEqual(parity["render_byte_equal"], parity["tasks"])

    def test_a_hanging_function_costs_a_command_at_most_the_budget(self):
        ledger = Ledger(self.base / "hang", "dual")
        records = []

        def hang(record):
            if record["step"] == 3:
                ledger.fail_flag.write_text("hang")
            records.append(record)

        run_script(ledger, hang, tasks=2)
        save("dual-hang.jsonl", records)
        slow = [r for r in records if r["step"] >= 4]
        self.assertTrue(slow)
        # The first hanging request waits out the budget; the breaker keeps the rest off the network.
        self.assertTrue(all(r["seconds"] < 2.0 + 1.5 for r in slow), [r["seconds"] for r in slow])
        self.assertTrue(sum(r["seconds"] > 1.5 for r in slow) <= 1, [r["seconds"] for r in slow])
        self.assertGreater(len(ledger.outbox()), 0)


class OutputIdentityTests(unittest.TestCase):
    def test_stdout_stderr_exit_codes_and_files_are_identical_in_files_and_dual_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "ledger"
            runs = {}
            trees = {}
            for mode in ("files", "dual"):
                if base.exists():
                    base.rename(Path(directory) / f"ledger-{mode}-previous")
                ledger = Ledger(base, mode)
                runs[mode] = run_script(ledger)
                trees[mode] = {str(p.relative_to(ledger.root)): p.read_bytes()
                               for p in sorted(ledger.root.rglob("*")) if p.is_file() and ".lock" not in p.name
                               and p.name != ".owner-index"}   # fingerprints: no two ledgers have the same
                if mode == "dual":
                    self.assertTrue(ledger.parity()["pass"])
            lines = []
            for files_run, dual_run in zip(runs["files"], runs["dual"]):
                same = all(files_run[k] == dual_run[k] for k in ("code", "stdout", "stderr"))
                lines.append({"step": files_run["step"], "argv": files_run["argv"], "code": files_run["code"],
                              "identical": same})
            save("output-identity.jsonl", lines)
            for mode in ("files", "dual"):   # the raw outputs, for a plain `diff` of the two runs
                save(f"output-{mode}.jsonl", [{key: run[key] for key in ("step", "argv", "code", "stdout", "stderr")}
                                              for run in runs[mode]])
            self.assertEqual(len(runs["files"]), len(runs["dual"]))
            self.assertGreaterEqual(len(lines), 100)
            for files_run, dual_run in zip(runs["files"], runs["dual"]):
                with self.subTest(step=files_run["step"]):
                    self.assertEqual((files_run["code"], files_run["stdout"], files_run["stderr"]),
                                     (dual_run["code"], dual_run["stdout"], dual_run["stderr"]))
            self.assertEqual(trees["files"], trees["dual"])


if __name__ == "__main__":
    unittest.main()
