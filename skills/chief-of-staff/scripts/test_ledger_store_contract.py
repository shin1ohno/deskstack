"""Contract tests for the ledger storage seam (ledger design, step M2).

LedgerStoreContract states what every backend behind ledger_store.open() must do, through the store's
public methods only. FileStoreContract binds it to FileStore on a temporary root; a later backend adds
its own binding (make_store and post_inbox) and runs the same cases. FileLayoutTest pins the bytes of
today's file layout, which only FileStore promises. RemoteStoreContract runs the cases over the in-process ledger
service, whose rules the shared fixture meets: a new task starts queued and changes state by a step tasks.py takes. OpenTest covers backend selection by config.json,
and the CLI cases check that a refused config stops every caller before it touches the ledger. The Ruby
twin (ledger_store.rb, used by board.rb) is checked against the Python store on the same layout.
"""

import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

import ledger_model as model
import ledger_store
import test_remote_store

SCRIPTS = Path(__file__).resolve().parent
RUBY = shutil.which("ruby")
A, B, C = "a" * 16, "b" * 16, "c" * 16


def task(task_id, **fields):
    return {"id": task_id, "owner": "/socket#w1:p1", "state": "queued", "topic": "Topic é", "attempts": [],
            "history": [], **fields}


class LedgerStoreContract:
    """Backend-neutral cases. A binding provides make_store(root), post_inbox(store, task_id, name, data),
    corrupt_task(task_id) (an unparsable record), second_holder_refused() (True when another holder
    cannot take the ledger lock now) and assert_reposted_name_refused(task_id, name) (a message posted
    again under an acknowledged name never becomes a second unread entry)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir(mode=0o700)  # commands meet a root their lock() already created
        self.store = self.make_store(self.root)

    # --- task records ---------------------------------------------------------

    def test_saved_task_reads_back_equal(self):
        record = task(A, history=[{"at": "2026-01-01T00:00:00+00:00", "note": "made"}], checks=[{"id": 1}])
        self.store.save_task(record)
        self.assertEqual(self.store.read_task(A), record)
        record["state"] = "needs-user"
        self.store.save_task(record)
        self.assertEqual(self.store.read_task(A)["state"], "needs-user")

    def test_missing_task_raises_file_not_found(self):
        self.store.save_task(task(A))
        with self.assertRaises(FileNotFoundError):
            self.store.read_task(B)

    def test_invalid_task_id_is_refused_before_any_access(self):
        for bad in ("../" + A, A.upper(), A[:-1], A + "0", ""):
            with self.assertRaisesRegex(ValueError, "^invalid task ID$"):
                self.store.read_task(bad)
            with self.assertRaisesRegex(ValueError, "^invalid task ID$"):
                self.store.save_task(task(bad))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_scan_yields_every_task_in_id_order(self):
        for task_id in (C, A, B):
            self.store.save_task(task(task_id))
        self.assertEqual([t["id"] for t in self.store.iter_tasks()], [A, B, C])
        self.assertEqual(sorted(t["id"] for t in self.store.iter_tasks(ordered=False)), [A, B, C])
        self.assertEqual([n for n in self.store.task_names() if n in (A, B, C)], [A, B, C])
        self.assertEqual(json.loads(self.store.read_task_bytes(B)), task(B))

    def test_scan_of_an_empty_ledger_is_empty(self):
        self.assertEqual(list(self.store.iter_tasks()), [])

    def test_unreadable_record_fails_the_scan_unless_skipped(self):
        self.store.save_task(task(A))
        self.store.save_task(task(C))
        self.corrupt_task(B)
        with self.assertRaises(ValueError):
            list(self.store.iter_tasks())
        self.assertEqual([t["id"] for t in self.store.iter_tasks(skip_unreadable=True)], [A, C])

    # --- named records -----------------------------------------------------------

    def test_named_records_default_empty_and_round_trip(self):
        self.assertEqual(self.store.read_records("linear-parents.json"), {})
        records = {"ABC-1": {"state": "Todo", "note": "é"}}
        self.store.save_records("linear-parents.json", records)
        self.assertEqual(self.store.read_records("linear-parents.json"), records)
        self.assertEqual(self.store.read_records("linear-projects.json"), {})

    # --- locks ---------------------------------------------------------------------

    def test_lock_is_exclusive_while_held(self):
        self.assertFalse(self.store.lock_exists())
        with self.store.lock():
            self.assertTrue(self.store.lock_exists())
            self.assertTrue(self.second_holder_refused())
        self.assertFalse(self.second_holder_refused())
        with self.store.shared_lock():
            self.assertFalse(self.second_holder_refused())

    def test_shared_lock_never_creates_the_lock(self):
        with self.assertRaises(FileNotFoundError):
            with self.store.shared_lock():
                pass
        self.assertFalse(self.store.lock_exists())

    def test_prune_lock_admits_one_holder(self):
        first = self.store.try_prune_lock()
        self.addCleanup(first.close)
        self.assertIsNotNone(first)
        self.assertIsNone(self.store.try_prune_lock())
        first.close()
        again = self.store.try_prune_lock()
        self.assertIsNotNone(again)
        again.close()

    # --- inbox ----------------------------------------------------------------------

    def test_inbox_absent_is_none(self):
        self.store.save_task(task(A))
        with self.store.inbox(A) as inbox:
            self.assertIsNone(inbox)
        with self.assertRaisesRegex(ValueError, "^the task has no inbox$"):
            self.store.ack_inbox(A, "1-1-0123456789abcdef.json")

    def test_inbox_lists_reads_and_acks(self):
        self.store.save_task(task(A))
        first, second = "1-1-0123456789abcdef.json", "1-2-0123456789abcdef.json"
        self.post_inbox(self.store, A, first, b'{"kind": "step"}')
        self.post_inbox(self.store, A, second, b'{"kind": "done"}')
        with self.store.inbox(A) as inbox:
            self.assertEqual(sorted(inbox.names()), [first, second])
            self.assertEqual(inbox.read(second, 8192), (b'{"kind": "done"}', None))
        self.assertEqual(self.store.inbox_names(A), [first, second])
        self.assertEqual(self.store.read_inbox_file(A, first, 8192), b'{"kind": "step"}')
        self.store.ack_inbox(A, first)
        with self.store.inbox(A) as inbox:
            self.assertNotIn(first, inbox.names())
            self.assertIn(second, inbox.names())
            with self.assertRaises(FileNotFoundError):
                inbox.read(first, 8192)
        with self.assertRaisesRegex(ValueError, "^no such unread inbox entry$"):
            self.store.ack_inbox(A, first)
        self.assert_reposted_name_refused(A, first)

    def test_inbox_read_refuses_oversized_entries(self):
        self.store.save_task(task(A))
        name = "1-1-0123456789abcdef.json"
        self.post_inbox(self.store, A, name, b"x" * 8193)
        with self.store.inbox(A) as inbox:
            self.assertEqual(inbox.read(name, 8192), (None, "exceeds 8 KiB"))
        self.assertEqual(len(self.store.read_inbox_file(A, name, 8192)), 8193)

    # --- watchers -------------------------------------------------------------------

    def test_watcher_records_round_trip_and_default(self):
        self.assertEqual(self.store.read_watcher("k.json", {"none": 1}), {"none": 1})
        self.store.write_watcher("k.json", {"pid": 7, "tasks": ["é"]})
        self.assertEqual(self.store.read_watcher("k.json", None), {"pid": 7, "tasks": ["é"]})
        self.store.append_watcher("k.pr-events.jsonl", b'{"a": 1}\n')
        self.store.append_watcher("k.pr-events.jsonl", b'{"a": 2}\n')
        self.assertEqual(self.store.read_watcher_bytes("k.pr-events.jsonl").splitlines(), [b'{"a": 1}', b'{"a": 2}'])
        self.store.remove_watcher("k.json")
        self.store.remove_watcher("k.json")
        self.assertEqual(self.store.read_watcher("k.json", "gone"), "gone")


class FileStoreContract(LedgerStoreContract, unittest.TestCase):
    def make_store(self, root):
        store = ledger_store.open(root)
        self.assertIsInstance(store, ledger_store.FileStore)
        return store

    def second_holder_refused(self):
        """Another reader's non-blocking shared flock on its own open file description."""
        with (self.root / ".lock").open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def post_inbox(self, store, task_id, name, data):
        inbox = store.task_dir(task_id) / "inbox"
        inbox.mkdir(mode=0o700, exist_ok=True)
        (inbox / name).write_bytes(data)

    def corrupt_task(self, task_id):
        path = self.store.task_path(task_id)
        path.parent.mkdir(mode=0o700)
        path.write_text('{"id": "%s", ' % task_id)

    def assert_reposted_name_refused(self, task_id, name):
        self.post_inbox(self.store, task_id, name, b"{}")
        with self.assertRaisesRegex(ValueError, "^inbox/read already holds an entry with this name$"):
            self.store.ack_inbox(task_id, name)


class RemoteStoreContract(FileStoreContract):
    """The contract on a ledger whose service is authoritative; FileStoreContract's lock and inbox hooks apply, since
    both stay with the files."""

    def make_store(self, root):
        host = test_remote_store.Host(self.tmp.name, "host")
        config = json.loads(host.config.read_text())
        host.config.write_text(json.dumps({**config, "ledger_root": str(root)}))
        host.root = root
        store = host.open()
        self.assertEqual(store.backend, "remote")
        return store

    def corrupt_task(self, task_id):
        """Events the service cannot replay."""
        items = self.store.remote.store
        for (pk, sk), body in ((model.index_key("TASK", task_id), {"task": task_id}),
                               (model.event_key(task_id, 1), {"doc": '{"id": "%s", ' % task_id})):
            self.assertTrue(items.put_if_absent({"pk": pk, "sk": sk, **body}))


class FileLayoutTest(unittest.TestCase):
    """The bytes and modes of today's layout (FileStore only)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "deep" / "state"
        self.store = ledger_store.open(self.root)

    def test_task_record_bytes_and_modes(self):
        self.root.mkdir(parents=True)
        record = task(A)
        self.store.save_task(record)
        path = self.root / A / "task.json"
        self.assertEqual(path.read_bytes(), (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["task.json"])

    def test_named_record_bytes(self):
        self.root.mkdir(parents=True)
        self.store.save_records("linear-projects.json", {"remote:x": {"team": "ABC"}})
        self.assertEqual((self.root / "linear-projects.json").read_text(),
                         '{\n  "remote:x": {\n    "team": "ABC"\n  }\n}\n')

    def test_lock_creates_private_root_and_lock_file(self):
        with self.store.lock():
            pass
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.root.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.root / ".lock").stat().st_mode), 0o600)

    def test_lock_refuses_a_lock_that_is_not_a_regular_file(self):
        (self.root / ".lock").mkdir(parents=True)
        with self.assertRaises(OSError):
            with self.store.lock():
                pass

    def test_journal_appends_lines_to_a_private_day_file(self):
        self.root.mkdir(parents=True)
        first = self.store.append_journal("2026-01-02.md", "- 03:04 one\n")
        second = self.store.append_journal("2026-01-02.md", "- 03:05 two é\n")
        self.assertEqual(first, second)
        self.assertEqual(first, self.root / "journal" / "2026-01-02.md")
        self.assertEqual(first.read_text(encoding="utf-8"), "- 03:04 one\n- 03:05 two é\n")
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(first.parent.stat().st_mode), 0o700)

    def test_journal_refuses_a_symlinked_directory(self):
        self.root.mkdir(parents=True)
        (self.root / "elsewhere").mkdir()
        (self.root / "journal").symlink_to(self.root / "elsewhere")
        with self.assertRaisesRegex(ValueError, "must be a real directory"):
            self.store.append_journal("2026-01-02.md", "- 03:04 one\n")
        self.assertEqual(list((self.root / "elsewhere").iterdir()), [])

    def test_ack_moves_the_file_into_read(self):
        self.root.mkdir(parents=True)
        self.store.save_task(task(A))
        inbox = self.root / A / "inbox"
        inbox.mkdir()
        (inbox / "1-1-0123456789abcdef.json").write_bytes(b"{}")
        self.store.ack_inbox(A, "1-1-0123456789abcdef.json")
        self.assertEqual((inbox / "read" / "1-1-0123456789abcdef.json").read_bytes(), b"{}")
        self.assertEqual(stat.S_IMODE((inbox / "read").stat().st_mode), 0o700)

    def test_inbox_refuses_symlinks(self):
        self.root.mkdir(parents=True)
        self.store.save_task(task(A))
        inbox = self.root / A / "inbox"
        inbox.mkdir()
        (self.root / "target.json").write_bytes(b"{}")
        (inbox / "1-1-0123456789abcdef.json").symlink_to(self.root / "target.json")
        with self.store.inbox(A) as box:
            self.assertEqual(box.read("1-1-0123456789abcdef.json", 8192), (None, "not a regular file"))
        self.assertIsNone(self.store.read_inbox_file(A, "1-1-0123456789abcdef.json", 8192))
        self.store.save_task(task(B))
        (self.root / B / "inbox").symlink_to(inbox)
        with self.assertRaisesRegex(ValueError, "must be a real directory"):
            with self.store.inbox(B):
                pass

    def test_watcher_files_are_private(self):
        self.store.write_watcher("k.json", {"pid": 1})
        self.store.append_watcher("k.pr-events.jsonl", b"{}\n")
        watchers = self.root / "watchers"
        self.assertEqual((watchers / "k.json").read_text(encoding="utf-8"), '{"pid": 1}\n')
        self.assertEqual(stat.S_IMODE(watchers.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((watchers / "k.pr-events.jsonl").stat().st_mode), 0o600)

    def test_scan_reads_every_directory_holding_a_record(self):
        # Path.glob("*") matches hidden names too, so a record under .hidden/ is scanned, as before M2.
        self.root.mkdir(parents=True)
        self.store.save_task(task(A))
        hidden = self.root / ".hidden"
        hidden.mkdir()
        (hidden / "task.json").write_text(json.dumps(task(B)))
        (self.root / "journal").mkdir()
        self.assertEqual([t["id"] for t in self.store.iter_tasks()], [B, A])
        self.assertEqual(self.store.task_dirs(), [hidden, self.root / A])
        self.assertEqual(self.store.task_names(), [".hidden", A, "journal"])

    def test_root_level_report_is_replaced_whole(self):
        self.root.mkdir(parents=True)
        path = self.store.replace_root_text("reconcile-report.json", "one")
        self.store.replace_root_text("reconcile-report.json", "two")
        self.assertEqual(path.read_text(), "two")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["reconcile-report.json"])


class OpenTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def config(self, raw):
        (self.root / "config.json").write_text(raw, encoding="utf-8")

    def test_absent_config_or_files_backend_opens_the_file_store(self):
        self.assertIsInstance(ledger_store.open(self.root), ledger_store.FileStore)
        self.assertIsInstance(ledger_store.open(self.root / "not-yet"), ledger_store.FileStore)
        self.config('{"schema": 1, "backend": "files"}')
        store = ledger_store.open(self.root)
        self.assertIsInstance(store, ledger_store.FileStore)
        self.assertEqual(store.root, self.root)

    def test_other_backends_and_bad_configs_are_refused(self):
        cases = {
            '{"backend": "dynamodb"}': 'ledger backend "dynamodb" in %s is not supported yet; only "files" is',
            '{"backend": "sqlite", "path": "x"}': 'ledger config %s: backend "sqlite" is for boundary "work"',
            '{"schema": 1}': 'ledger backend null in %s is not supported yet; only "files" is',
            '["files"]': "ledger config %s must be a JSON object",
            '{"backend": ': "ledger config %s is not valid JSON",
        }
        for raw, message in cases.items():
            self.config(raw)
            with self.subTest(raw=raw):
                with self.assertRaises(ledger_store.ConfigError) as caught:
                    ledger_store.open(self.root)
                self.assertIsInstance(caught.exception, ValueError)
                self.assertEqual(str(caught.exception), message % (self.root / "config.json"))

    def test_unreadable_config_is_refused(self):
        (self.root / "config.json").mkdir()
        with self.assertRaisesRegex(ledger_store.ConfigError, "cannot be read: IsADirectoryError"):
            ledger_store.open(self.root)

    def test_default_root_follows_the_environment(self):
        previous = os.environ.get("COS_STATE_DIR")
        self.addCleanup(lambda: os.environ.__setitem__("COS_STATE_DIR", previous) if previous is not None
                        else os.environ.pop("COS_STATE_DIR", None))
        os.environ["COS_STATE_DIR"] = str(self.root / "x" / ".." / "y")
        self.assertEqual(ledger_store.default_root(), (self.root / "y").resolve())


class RefusedConfigCliTest(unittest.TestCase):
    """A refused config stops each script before it reads or writes the ledger."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "state"
        self.root.mkdir()
        (self.root / "config.json").write_text('{"backend": "dynamodb"}')
        self.env = dict(os.environ, COS_STATE_DIR=str(self.root), PYTHONDONTWRITEBYTECODE="1")
        self.message = 'ledger backend "dynamodb" in %s is not supported yet; only "files" is' % (
            self.root / "config.json")

    def run_script(self, *argv):
        return subprocess.run([sys.executable, *argv], env=self.env, text=True, capture_output=True, timeout=60)

    def assert_untouched(self):
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json"])

    def test_tasks_py_refuses_writers_and_readers(self):
        for argv in (["journal", "--owner", "o", "--text", "x"], ["prs", "--owner", "o"], ["list", "--owner", "o"]):
            result = self.run_script(str(SCRIPTS / "tasks.py"), *argv)
            self.assertEqual(result.returncode, 1, argv)
            self.assertEqual(json.loads(result.stderr), {"error": self.message})
        self.assert_untouched()

    def test_watch_pr_gate_prune_and_reconcile_refuse(self):
        result = self.run_script(str(SCRIPTS / "watch.py"), "status", "--owner", "o")
        self.assertEqual((result.returncode, json.loads(result.stderr)), (1, {"error": self.message}))
        result = self.run_script(str(SCRIPTS / "pr_gate.py"), "sweep", "--owner", "o")
        self.assertEqual((result.returncode, json.loads(result.stderr)), (1, {"error": self.message}))
        result = self.run_script(str(SCRIPTS / "prune.py"), "--terminal")
        self.assertEqual((result.returncode, json.loads(result.stdout)),
                         (1, {"status": "error", "detail": self.message}))
        result = self.run_script(str(SCRIPTS / "reconcile-scan.py"))
        self.assertEqual(result.returncode, 1)
        self.assertIn(self.message, result.stderr)
        self.assert_untouched()

    @unittest.skipUnless(RUBY, "ruby is not on PATH")
    def test_board_refuses(self):
        result = subprocess.run([RUBY, str(SCRIPTS / "board.rb"), "--dump-json", "--no-gh", "--state-dir",
                                 str(self.root)], env=dict(self.env, RUBYOPT="-EUTF-8"), text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "board.rb: %s\n" % self.message)


@unittest.skipUnless(RUBY, "ruby is not on PATH")
class RubyTwinTest(unittest.TestCase):
    """ledger_store.rb reads the layout ledger_store.py writes, and refuses the same configs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"
        self.root.mkdir()
        self.store = ledger_store.open(self.root)

    def ruby(self, program):
        script = 'require_relative %s\n%s' % (json.dumps(str(SCRIPTS / "ledger_store")), program)
        result = subprocess.run([RUBY, "-e", script, str(self.root)], text=True, capture_output=True, timeout=60,
                                env=dict(os.environ, RUBYOPT="-EUTF-8"))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_same_names_and_paths(self):
        for task_id in (B, A):
            self.store.save_task(task(task_id))
        self.store.write_watcher("k.json", {})
        seen = self.ruby('s = LedgerStore.open(ARGV[0])\n'
                         'n = s.task_names.sort\n'
                         'puts JSON.generate(names: n, records: n.map { |x| s.task_files(x).record }, '
                         'boxes: s.task_files(n[0]).inbox_boxes, spaces: s.root_file("worker-spaces.json"))')
        self.assertEqual(seen["names"], self.store.task_names())
        self.assertEqual(seen["records"], [str(self.root / n / "task.json") for n in self.store.task_names()])
        self.assertEqual(seen["records"][:2], [str(self.store.task_path(A)), str(self.store.task_path(B))])
        self.assertEqual(seen["boxes"], [str(self.store.task_dir(A) / "inbox"), str(self.store.task_dir(A) / "inbox" / "read")])
        self.assertEqual(seen["spaces"], str(self.root / "worker-spaces.json"))

    def test_same_refusals(self):
        program = ('begin\n  LedgerStore.open(ARGV[0])\n  puts JSON.generate(ok: true)\n'
                   'rescue LedgerStore::ConfigError => e\n  puts JSON.generate(error: e.message)\nend')
        for raw in ('{"backend": "files"}', '{"backend": "dynamodb"}', '{"backend": "é/x"}', '{}', "[1]", "{"):
            (self.root / "config.json").write_text(raw, encoding="utf-8")
            with self.subTest(raw=raw):
                try:
                    ledger_store.open(self.root)
                    expected = {"ok": True}
                except ledger_store.ConfigError as error:
                    expected = {"error": str(error)}
                self.assertEqual(self.ruby(program), expected)


if __name__ == "__main__":
    unittest.main()
