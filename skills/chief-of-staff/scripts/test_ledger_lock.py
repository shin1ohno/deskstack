"""The ledger lock of FileStore: who holds it, how long another command waits, and what a crash leaves.

A waiter runs in a process of its own with a deadline from the test, so a wait without a bound fails the test
instead of stopping it. The holders are real processes too: a lock dies with its process, not with a thread.
"""

import datetime
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import ledger_store  # noqa: E402

OWNER = "fixture#owner"
WAIT = 0.5      # the bound the waiters run with
TIMEOUT = 60    # a waiter still running then has no bound
# argv: the kind of lock and free text that the record must not repeat. Prints "held", then holds until stdin closes.
HOLDER = """
import sys
import ledger_store
with getattr(ledger_store.FileStore({root!r}), sys.argv[1])():
    print("held", flush=True)
    sys.stdin.read()
"""
# tasks.py with a short bound; the arguments are the command's.
WAITER = """
import sys
import ledger_store, tasks
ledger_store.LOCK_SECONDS = {seconds!r}
sys.exit(tasks.main(sys.argv[1:]))
"""


class LedgerLockTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "state"
        self.root.mkdir(mode=0o700)
        self.lock = self.root / ".lock"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("COS_")}
        self.env.update(COS_STATE_DIR=str(self.root), COS_LEDGER_CONFIG=str(self.base / "no-config.json"),
                        COS_LEDGER_STATE=str(self.base / "client-state"), PYTHONPATH=str(SCRIPTS))
        self.holder_script = self.base / "holder.py"
        self.holder_script.write_text(HOLDER.format(root=str(self.root)), encoding="utf-8")

    def hold(self, kind="lock"):
        """A process that holds the ledger lock until its stdin closes or it is killed."""
        process = subprocess.Popen([sys.executable, str(self.holder_script), kind, "free text"], env=self.env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "held\n")
        return process

    def waiter(self, *argv, seconds=WAIT):
        return subprocess.Popen([sys.executable, "-c", WAITER.format(seconds=seconds), *argv], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def refusal(self, *argv):
        """The error of a command that gave up its wait for the lock."""
        process = self.waiter(*argv)
        try:
            out, err = process.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            self.fail("%s was still waiting for the ledger lock after %d s" % (argv[0], TIMEOUT))
        self.assertEqual((process.returncode, out), (1, ""), err)
        return json.loads(err)["error"]

    def journal(self, text):
        return "journal", "--owner", OWNER, "--text", text

    def journal_text(self):
        return "".join(path.read_text(encoding="utf-8") for path in sorted((self.root / "journal").glob("*.md")))

    def test_the_lock_records_its_holder_while_it_is_held(self):
        before = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        holder = self.hold()
        record = json.loads(self.lock.read_text(encoding="utf-8"))
        after = datetime.datetime.now(datetime.timezone.utc)
        self.assertEqual((record["pid"], record["command"]), (holder.pid, "holder.py lock"))   # not the free text
        self.assertTrue(before <= datetime.datetime.fromisoformat(record["held_since"]) <= after, record)
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)
        holder.communicate()
        self.assertEqual(self.lock.read_bytes(), b"")

    def test_a_writer_and_a_reader_give_up_and_name_the_holder(self):
        holder = self.hold()
        since = json.loads(self.lock.read_text(encoding="utf-8"))["held_since"]
        for argv in (self.journal("refused"), ("prs", "--owner", OWNER)):
            with self.subTest(command=argv[0]):
                error = self.refusal(*argv)
                for part in (str(self.lock), "pid %d" % holder.pid, "holder.py lock", since):
                    self.assertIn(part, error)
        self.assertEqual(json.loads(self.lock.read_text(encoding="utf-8"))["pid"], holder.pid)
        self.assertFalse((self.root / "journal").exists())
        holder.communicate()
        done = self.waiter(*self.journal("accepted"))   # the control: the same command once the lock is free
        self.assertEqual((done.communicate(timeout=TIMEOUT)[1], done.returncode), ("", 0))
        self.assertIn("accepted", self.journal_text())

    def test_a_free_lock_needs_no_thread(self):
        store = ledger_store.FileStore(self.root)
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            for kind in (store.lock, store.shared_lock):
                with kind():
                    pass

    def test_a_waiter_gets_the_lock_when_it_is_released_in_time(self):
        holder = self.hold()
        waiting = self.waiter(*self.journal("after the wait"), seconds=TIMEOUT)
        self.addCleanup(waiting.communicate)
        self.addCleanup(waiting.kill)
        with self.assertRaises(subprocess.TimeoutExpired):
            waiting.wait(timeout=1.5)
        holder.communicate()
        self.assertEqual((waiting.communicate(timeout=TIMEOUT)[1], waiting.returncode), ("", 0))
        self.assertIn("after the wait", self.journal_text())

    def test_a_killed_holder_leaves_the_ledger_free(self):
        holder = self.hold()
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=TIMEOUT)
        self.assertEqual(json.loads(self.lock.read_text(encoding="utf-8"))["pid"], holder.pid)   # it could not clear it
        done = self.waiter(*self.journal("after the crash"))
        self.assertEqual((done.communicate(timeout=TIMEOUT)[1], done.returncode), ("", 0))
        self.assertIn("after the crash", self.journal_text())
        self.assertEqual(self.lock.read_bytes(), b"")

    def test_a_dead_holder_is_not_named_for_a_lock_that_a_reader_holds(self):
        dead = self.hold()
        dead.send_signal(signal.SIGKILL)
        dead.wait(timeout=TIMEOUT)
        self.hold("shared_lock")
        error = self.refusal(*self.journal("refused"))
        self.assertIn(str(self.lock), error)
        self.assertNotIn("pid %d" % dead.pid, error)

    def test_a_damaged_record_does_not_hide_the_refusal(self):
        self.hold()
        for damaged in (b"", b'{"pid": 1', b"[]", b"\xff", b'{"pid": "1"}',
                        b'{"pid": -1, "command": "x", "held_since": "y"}',
                        b'{"pid": 99999999999999999999, "command": "x", "held_since": "y"}'):
            with self.subTest(record=damaged):
                self.lock.write_bytes(damaged)
                self.assertIn(str(self.lock), self.refusal(*self.journal("refused")))

    def test_a_wait_that_was_given_up_does_not_take_the_lock_later(self):
        """The process that gave up lives on, as watch.py does: once the holder is gone, others get the lock."""
        holder, store = self.hold(), ledger_store.FileStore(self.root)
        with mock.patch.object(ledger_store, "LOCK_SECONDS", WAIT):
            for kind in (store.lock, store.shared_lock):
                with self.assertRaises(ledger_store.LockBusy), kind():
                    self.fail("the lock was held twice")
        holder.communicate()
        deadline = time.monotonic() + TIMEOUT
        while True:
            done = self.waiter(*self.journal("others go on"))
            if not done.communicate(timeout=TIMEOUT)[1] or time.monotonic() > deadline:
                break
        self.assertEqual(done.returncode, 0)


if __name__ == "__main__":
    unittest.main()
