#!/usr/bin/env python3
"""The ledger root's place and its move (plan 4.4): two ledgers are refused, a client config that names a
ledger_root makes no store create a root, ledger_move.py --check counts the processes that still hold a place,
and --apply then --rollback leave every record file as it was."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_site import use_fixture_site  # noqa: E402

import ledger_store  # noqa: E402

use_fixture_site()

SCRIPTS = Path(__file__).resolve().parent
TASKS = SCRIPTS / "tasks.py"
MOVE = SCRIPTS / "ledger_move.py"
BOARD = SCRIPTS / "board.rb"
RUBY = shutil.which("ruby")
OWNER = "/socket#w1:p1"
TASK_IDS = ("0123456789abcdef", "1111222233334444", "fedcba9876543210")


def tree_hashes(root):
    """{path relative to root: sha256} of every regular file under root."""
    found = {}
    for directory, _dirs, files in os.walk(root):
        for name in files:
            path = Path(directory, name)
            if path.is_file() and not path.is_symlink():
                found[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


class LedgerPlaces(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "home"
        self.old = self.home / ".local/state/chief-of-staff"
        self.new = self.home / ".local/state/deskstack/ledger"
        self.config = self.home / ".config/cos-ledger/config.json"
        self.config.parent.mkdir(parents=True)
        self.env = {key: value for key, value in os.environ.items() if key != "COS_STATE_DIR"}
        self.env.update(HOME=str(self.home), COS_LEDGER_CONFIG=str(self.config))
        self.write_config(ledger_root=str(self.new))
        self.old.mkdir(parents=True, mode=0o700)
        self.build_ledger(self.old)

    def write_config(self, **fields):
        self.config.write_text(json.dumps({"schema": 1, "backend": "files", **fields}))

    @staticmethod
    def build_ledger(root):
        """Three task records in the shape tasks.py writes, with an inbox message, a brief, a journal and a named
        record beside them."""
        states = ("accepted", "reviewing", "needs-user")
        for number, (task_id, state) in enumerate(zip(TASK_IDS, states)):
            task = {"id": task_id, "owner": OWNER if number < 2 else "/socket#w2:p1", "state": state,
                    "topic": "Sample Co. task %d" % number, "attempts": [], "history": []}
            (root / task_id / "inbox").mkdir(parents=True, mode=0o700)
            (root / task_id / "task.json").write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")
            (root / task_id / "brief-1.md").write_text("Brief for task %d.\n" % number)
            (root / task_id / "inbox" / "1-note.json").write_text(json.dumps({"kind": "note", "text": "x"}) + "\n")
        (root / "journal").mkdir(mode=0o700)
        (root / "journal" / "2026-12-21.md").write_text("- 09:00 Sample Co. journal line\n")
        (root / "linear-parents.json").write_text("{}\n")

    def run_script(self, script, *args, **env):
        return subprocess.run([sys.executable, str(script), *args], env={**self.env, **env}, text=True,
                              capture_output=True, timeout=60)

    def board(self):
        return subprocess.run([RUBY, str(BOARD), "--dump-json", "--no-gh"], env=self.env, text=True,
                              capture_output=True, timeout=60)

    def listing(self, **env):
        result = self.run_script(TASKS, "list", "--owner", OWNER, "--all", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def move(self, flag):
        result = self.run_script(MOVE, flag)
        return result.returncode, (json.loads(result.stdout) if result.stdout else None), result.stderr

    def alias(self):
        """The setup step's first half: the new place as a relative link to the old directory."""
        self.new.parent.mkdir(mode=0o700, exist_ok=True)
        self.new.symlink_to(os.path.relpath(self.old, self.new.parent))

    def test_two_real_directories_are_refused(self):
        self.new.mkdir(parents=True, mode=0o700)
        self.write_config()   # no ledger_root: the root comes from the two places
        for name, env in {"default": {}, "COS_STATE_DIR": {"COS_STATE_DIR": str(self.old)}}.items():
            with self.subTest(name):
                result = self.run_script(TASKS, "list", "--owner", OWNER, "--all", **env)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("two ledger roots", json.loads(result.stderr)["error"])
        if RUBY:
            result = self.board()
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("two ledger roots", result.stderr)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "COS_LEDGER_CONFIG": str(self.config)}):
            os.environ.pop("COS_STATE_DIR", None)
            with self.assertRaises(ledger_store.ConfigError):
                ledger_store.default_root()
        code, _summary, stderr = self.move("--apply")
        self.assertEqual(code, 1)
        self.assertIn("two ledgers", stderr)
        self.assertEqual(list(self.new.iterdir()), [])
        # The same directory under both names is one ledger.
        self.new.rmdir()
        self.alias()
        self.assertEqual(json.loads(self.listing())["tasks"][0]["id"], TASK_IDS[0])
        if RUBY:
            result = self.board()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(TASK_IDS[0], result.stdout)

    def test_ledger_root_set_creates_no_root(self):
        missing = self.home / ".local/state/other-ledger"
        result = self.run_script(TASKS, "list", "--owner", OWNER, COS_STATE_DIR=str(missing))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no ledger root is created", json.loads(result.stderr)["error"])
        self.assertFalse(os.path.lexists(missing))
        # The configured root itself, reached by the default order, is not made either.
        self.old.rename(self.home / "elsewhere")
        result = self.run_script(TASKS, "list", "--owner", OWNER)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse(os.path.lexists(self.new))
        self.assertFalse(os.path.lexists(self.old))
        # The host's client config rules: a config path passed to open() that names no ledger_root lifts nothing.
        other = self.home / "other-config.json"
        other.write_text(json.dumps({"schema": 1, "backend": "files"}))
        with mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.config)}):
            store = ledger_store.open(missing, client_config=other)
            for name, write in {"watcher": lambda: store.write_watcher("w.json", {}),
                                "watcher line": lambda: store.append_watcher("w.jsonl", b"x\n"),
                                "prune lock": store.try_prune_lock}.items():
                with self.subTest(name), self.assertRaises(ledger_store.RootMissing):
                    write()
                self.assertFalse(os.path.lexists(missing))
        # Without a ledger_root the command still makes its root, as before.
        self.write_config()
        self.listing(COS_STATE_DIR=str(missing))
        self.assertTrue(missing.is_dir())

    def test_check_counts_live_argv_holding_the_old_root(self):
        def holder(*argv):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", *argv],
                                     env=self.env, cwd=self.tmp.name)
            self.addCleanup(child.wait)
            self.addCleanup(child.send_signal, signal.SIGKILL)
            return child

        self.alias()   # the setup step has run: the client config's ledger_root is the link to this ledger
        other = holder(str(self.old) + "-v2")   # another name, not a place: never counted
        live = holder("COS_STATE_DIR=%s" % self.old, "--task-dir", str(self.old / TASK_IDS[0]))
        code, report, _ = self.move("--check")
        self.assertEqual(code, 1)
        self.assertEqual(report["blockers"]["argv"], [live.pid])
        self.assertEqual(report["counts"]["argv"], 1)
        self.assertNotIn(other.pid, report["blockers"]["argv"])
        before = tree_hashes(self.old)
        code, _summary, stderr = self.move("--apply")
        self.assertEqual(code, 1)
        self.assertIn("blocked", stderr)
        self.assertTrue(self.old.is_dir() and not self.old.is_symlink())
        self.assertEqual(os.readlink(self.new), "../chief-of-staff")
        self.assertEqual(tree_hashes(self.old), before)
        live.kill()
        live.wait()
        code, report, _ = self.move("--check")
        self.assertEqual((code, report["counts"]["argv"], report["ready"]), (0, 0, True))
        # A client config that names no ledger_root, or another one, blocks the move as well.
        for fields in ({}, {"ledger_root": str(self.home / "elsewhere")}):
            self.write_config(**fields)
            code, report, _ = self.move("--check")
            self.assertEqual(code, 1, fields)
            self.assertIsNotNone(report["blockers"]["client_config"])

    def test_apply_then_rollback_keeps_every_record(self):
        self.alias()
        views = {"default": {}, "old path": {"COS_STATE_DIR": str(self.old)},
                 "link": {"COS_STATE_DIR": str(self.new)}}
        expected = self.listing()
        for name, env in views.items():
            with self.subTest("before", view=name):
                self.assertEqual(self.listing(**env), expected)
        records = tree_hashes(self.old)
        inode = self.old.stat().st_ino

        def moved():
            self.assertTrue(self.new.is_dir() and not self.new.is_symlink())
            self.assertEqual(self.old.resolve(), self.new)
            self.assertEqual(os.readlink(self.old), "deskstack/ledger")
            self.assertEqual((tree_hashes(self.new), self.new.stat().st_ino), (records, inode))

        code, summary, stderr = self.move("--apply")
        self.assertEqual(code, 0, stderr)
        self.assertEqual((summary["state_before"], summary["state_after"]), ("aliased", "moved"))
        moved()
        for name, env in views.items():
            with self.subTest("moved", view=name):
                self.assertEqual(self.listing(**env), expected)
        code, summary, _ = self.move("--apply")
        self.assertEqual((code, summary["steps"]), (0, []))
        code, summary, stderr = self.move("--rollback")
        self.assertEqual(code, 0, stderr)
        self.assertEqual((summary["state_before"], summary["state_after"]), ("moved", "aliased"))
        self.assertTrue(self.old.is_dir() and not self.old.is_symlink())
        self.assertEqual(os.readlink(self.new), "../chief-of-staff")
        self.assertEqual((tree_hashes(self.old), self.old.stat().st_ino), (records, inode))
        for name, env in views.items():
            with self.subTest("rolled back", view=name):
                self.assertEqual(self.listing(**env), expected)
        # An --apply that stopped after its rename is finished by the next one.
        self.new.unlink()
        self.old.rename(self.new)
        code, summary, stderr = self.move("--apply")
        self.assertEqual(code, 0, stderr)
        self.assertEqual((summary["state_before"], summary["state_after"]), ("half", "moved"))
        moved()
        self.assertEqual(self.listing(), expected)
        # A host that never had ~/.local/state/deskstack, its client config naming the old place: --rollback from
        # legacy makes the directory, then the link.
        code, _, stderr = self.move("--rollback")
        self.assertEqual(code, 0, stderr)
        self.new.unlink()
        self.new.parent.rename(self.new.parent.with_name("deskstack-away"))
        self.write_config(ledger_root=str(self.old))
        code, summary, stderr = self.move("--rollback")
        self.assertEqual(code, 0, stderr)
        self.assertEqual((summary["state_before"], summary["state_after"]), ("legacy", "aliased"))
        self.assertEqual(os.readlink(self.new), "../chief-of-staff")
        self.assertEqual((tree_hashes(self.old), self.old.stat().st_ino), (records, inode))


if __name__ == "__main__":
    unittest.main()
