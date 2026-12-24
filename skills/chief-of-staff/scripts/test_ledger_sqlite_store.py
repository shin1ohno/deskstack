"""The SQLite ledger backend of a work-boundary host, behind ledger_store.open() (ledger design
sections 4.3-4.5 and 14, step M4w).

SqliteStoreContract runs the backend-neutral store contract (test_ledger_store_contract.LedgerStoreContract)
against the store a work client config selects. WorkBoundaryConfigTest is the C13 guard: a work-boundary
config never opens with a non-local backend or a personal AWS field. WorkProMigrationTest follows design 4.5
on a ledger built like tasks.py writes it: freeze, import, flip the client config, then C1-C10 on the store
the seam opened, with socket connections refused, plus the C13 doctor. ExportRoundTripTest writes through the
seam and checks that ledger_export --to files and a re-import keep every task (the rollback path).
"""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import ledger_conservation as conservation  # noqa: E402
import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_store  # noqa: E402
import sqlite_store  # noqa: E402
import test_ledger_store_contract as contract  # noqa: E402
from item_store import SqliteItemStore  # noqa: E402
from test_ledger_import import ORIGIN, OWNER, T1, T2, build_ledger, skills_record  # noqa: E402

T3 = "3333333333333333"
ARN = "arn:aws:iam::123456789012:role/cos-ledger-controller"
FUNCTION_URL = "https://" + "a" * 32 + ".lambda-url.ap-northeast-1.on.aws/"


def make_db(db):
    """An empty SQLite ledger file, as `ledger_import.py --to sqlite:` leaves one: open() never creates it."""
    SqliteItemStore(db).close()
    return db


def write_config(config_path, root, db, **fields):
    config = {"schema": 1, "boundary": "work", "backend": "sqlite", "path": str(db), "ledger_root": str(root)}
    config.update(fields)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return config_path


@contextlib.contextmanager
def client_config(path):
    previous = os.environ.get(ledger_store.CLIENT_CONFIG_ENV)
    os.environ[ledger_store.CLIENT_CONFIG_ENV] = str(path)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(ledger_store.CLIENT_CONFIG_ENV, None)
        else:
            os.environ[ledger_store.CLIENT_CONFIG_ENV] = previous


@contextlib.contextmanager
def no_network():
    real = socket.socket.connect

    def refuse(*_args, **_kwargs):
        raise AssertionError("the SQLite backend must not use the network")

    socket.socket.connect = refuse
    try:
        yield
    finally:
        socket.socket.connect = real


def new_task(task_id, **fields):
    task = {"id": task_id, "owner": OWNER, "topic": "made on work-mac", "cwd": "/tmp", "scope": "s",
            "acceptance": ["a"], "state": "queued", "max_attempts": 3, "attempts": [],
            "history": [{"at": "2026-12-11T00:00:00+00:00", "state": "queued", "note": "Task created", "evidence": []}],
            "fresh_worker": False, "contract": "envelope-v1", "created_at": "2026-12-11T00:00:00+00:00",
            "last_report": None, "report_pending": False, "updated_at": "2026-12-11T00:00:00+00:00"}
    task.update(fields)
    return task


class SqliteStoreContract(contract.LedgerStoreContract, unittest.TestCase):
    """The store contract on the sqlite backend, selected by a work client config outside the root."""

    def make_store(self, root):
        outside = Path(self.tmp.name) / "client"
        outside.mkdir(mode=0o700)
        config = write_config(outside / "config.json", root, make_db(outside / "state" / "ledger.sqlite3"))
        with client_config(config):
            store = ledger_store.open(root)
        self.assertIsInstance(store, sqlite_store.SqliteStore)
        self.addCleanup(store.close)
        return store

    def second_holder_refused(self):
        import fcntl
        with (self.root / ".lock").open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def post_inbox(self, store, task_id, name, data):
        """A worker message in the layout ledger_import writes (W#<task>#<attempt>/MSG#<name>); False when the
        name is taken (fact keys are create-only)."""
        match = ledger_import.INBOX_ATTEMPT.match(name)
        number = int(match.group(1)) if match else 0
        store.items.put_if_absent({"pk": "T#" + task_id, "sk": f"WP#{number:04d}", "attempt": number})
        return store.items.put_if_absent({"pk": model.worker_pk(task_id, number), "sk": "MSG#" + name,
                                          **ledger_import.body_attrs(data)})

    def corrupt_task(self, task_id):
        index, event = model.index_key("TASK", task_id), model.event_key(task_id, 1)
        self.store.items.put_if_absent({"pk": index[0], "sk": index[1], "task": task_id})
        self.store.items.put_if_absent({"pk": event[0], "sk": event[1], "doc": '{"id": "%s", ' % task_id})

    def assert_reposted_name_refused(self, task_id, name):
        self.assertFalse(self.post_inbox(self.store, task_id, name, b"{}"))
        with self.assertRaisesRegex(ValueError, "^no such unread inbox entry$"):
            self.store.ack_inbox(task_id, name)


class SqliteStoreBehaviourTest(unittest.TestCase):
    """What the sqlite backend adds to the contract: kernel indices, refused file paths, secrets."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "state"
        self.root.mkdir(mode=0o700)
        self.config = write_config(base / "config.json", self.root, make_db(base / "db" / "ledger.sqlite3"))
        self.store = ledger_store.open(self.root, client_config=self.config)
        self.addCleanup(self.store.close)

    def test_a_saved_task_moves_through_the_kernel_indices(self):
        self.store.save_task(new_task(T3, state="running"))
        self.assertEqual([item["task"] for item in self.store.ledger.live(OWNER)], [T3])
        task = self.store.read_task(T3)
        task.update(state="cancelled", updated_at="2026-12-11T01:00:00+00:00")
        task["history"].append({"at": "2026-12-11T01:00:00+00:00", "state": "cancelled", "note": "stop", "evidence": []})
        self.store.save_task(task)
        self.assertEqual(self.store.ledger.live(OWNER), [])
        self.assertEqual([item["task"] for item in self.store.ledger.done("2026-12")], [T3])
        self.assertEqual(self.store.read_task(T3), task)
        self.assertEqual(self.store.ledger.head(T3)["seq"], 3)   # imported snapshot, its history, one change

    def test_saving_the_same_task_twice_adds_no_event(self):
        self.store.save_task(new_task(T3))
        seq = self.store.ledger.head(T3)["seq"]
        self.store.save_task(new_task(T3))
        self.assertEqual(self.store.ledger.head(T3)["seq"], seq)

    def test_a_secret_shaped_value_never_lands_in_the_store(self):
        self.store.save_task(new_task(T3))
        task = self.store.read_task(T3)
        task["scope"] = "token ghp_" + "A" * 36
        with self.assertRaises(ValueError):
            self.store.save_task(task)
        self.assertEqual(self.store.read_task(T3)["scope"], "s")

    def test_a_save_raced_by_another_writer_raises_and_keeps_the_other_write(self):
        """Review M4w N5 (mutant "a kernel Conflict is swallowed"): another writer commits between save_task's
        HEAD read and its submit; the late save must raise the kernel's conflict, never return as if saved."""
        self.store.save_task(new_task(T3))
        other = ledger_store.open(self.root, client_config=self.config)
        self.addCleanup(other.close)
        mine = self.store.read_task(T3)
        mine["history"].append({"at": "2026-12-11T00:04:00+00:00", "state": "queued", "note": "from a", "evidence": []})
        submit = self.store.ledger.submit

        def racing_submit(command):
            theirs = other.read_task(T3)
            theirs["history"].append({"at": "2026-12-11T00:04:01+00:00", "state": "queued", "note": "from b",
                                      "evidence": []})
            other.save_task(theirs)
            return submit(command)

        self.store.ledger.submit = racing_submit
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.store.save_task(mine)
        self.assertEqual([entry["note"] for entry in other.read_task(T3)["history"]], ["Task created", "from b"])

    def test_file_path_calls_are_refused_and_write_nothing(self):
        for name in sqlite_store.FILE_PATH_METHODS:
            with self.subTest(name=name):
                with self.assertRaises(sqlite_store.Unsupported):
                    getattr(self.store, name)(T3)
        self.assertTrue(issubclass(sqlite_store.Unsupported, ValueError))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_journal_lines_append_in_order(self):
        self.store.append_journal("2026-12-11.md", "- 09:00 one\n")
        self.store.append_journal("2026-12-11.md", "- 09:01 two\n")
        lines = [item["text"] for item in self.store.ledger.journal_lines("2026-12-11")]
        self.assertEqual(lines, ["- 09:00 one\n", "- 09:01 two\n"])

    def test_journal_lines_keep_insertion_order_within_one_millisecond(self):
        """CI flake on test_journal_lines_append_in_order: the kernel keys a line N#<now ms>#<random id>, so two
        appends in one millisecond read back in id order. Forced here: a frozen clock and ids that sort
        backwards (then a clock that steps back) must still read back in the order the lines were written."""
        ids = iter(["f" * 32, "e" * 32, "0" * 32, "1" * 32])
        self.store.ledger.new_id = lambda: next(ids)
        now = [0.0]
        self.store.ledger.clock = lambda: now[0]
        for at, text in ((1765411200.0, "- 09:00 one\n"), (1765411200.0, "- 09:00 two\n"),
                         (1765411199.0, "- 08:59 three\n")):
            now[0] = at
            self.store.append_journal("2026-12-11.md", text)
        lines = [item["text"] for item in self.store.ledger.journal_lines("2026-12-11")]
        self.assertEqual(lines, ["- 09:00 one\n", "- 09:00 two\n", "- 08:59 three\n"])

    def test_only_the_two_linear_records_are_kept(self):
        self.store.save_records("linear-parents.json", {"ABC-1": {"note": "é"}})
        self.assertEqual(self.store.read_records("linear-parents.json"), {"ABC-1": {"note": "é"}})
        with self.assertRaises(sqlite_store.Unsupported):
            self.store.save_records("other.json", {})

    def test_a_skills_record_is_written_and_read_through_the_seam(self):
        attempts = [{"number": n, "nonce": f"{n:016x}", "pane": None} for n in (1, 2, 3)]
        self.store.save_task(new_task(T1, attempts=attempts))
        owner = self.store.read_task(T1)["owner"]
        first, second = skills_record(T1, 1), skills_record(T1, 2)
        self.assertTrue(self.store.skills_record(owner, first).applied)
        self.assertFalse(self.store.skills_record(owner, first).applied)
        self.store.skills_record(owner, second)
        page = self.store.skills_records("2026-12", limit=1)
        self.assertEqual(page["records"], [first])
        self.assertEqual(self.store.skills_records("2026-12", page["next"]), {"records": [second], "next": None})
        for controller, record in ((owner + "9", skills_record(T1, 3)), (owner, skills_record(T1, 3, path="/p")),
                                   (owner, {**first, "host": "other"})):
            with self.subTest(controller=controller), self.assertRaises(ValueError):
                self.store.skills_record(controller, record)
        with self.assertRaises(ValueError):
            self.store.skills_records("December")
        self.assertEqual(self.store.skills_records("2026-12")["records"], [first, second])

    def test_shared_layout_constants_match_the_importer(self):
        self.assertEqual(sqlite_store.RECORDS, ledger_import.RECORDS)
        self.assertEqual(sqlite_store.INBOX_ATTEMPT.pattern, ledger_import.INBOX_ATTEMPT.pattern)
        for raw in ("é text\n".encode(), b"\xff\xfe binary"):
            self.assertEqual(sqlite_store.body_attrs(raw), ledger_import.body_attrs(raw))
            self.assertEqual(sqlite_store.body_bytes(sqlite_store.body_attrs(raw)), raw)


class WorkBoundaryConfigTest(unittest.TestCase):
    """C13 guard: a work-boundary config opens only a local backend and carries nothing of personal AWS."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "state"
        self.root.mkdir(mode=0o700)
        self.db = self.base / "db" / "ledger.sqlite3"
        self.path = self.base / "config.json"

    def open_with(self, **fields):
        write_config(self.path, self.root, self.db, **fields)
        store = ledger_store.open(self.root, client_config=self.path)
        if isinstance(store, sqlite_store.SqliteStore):
            self.addCleanup(store.close)
        return store

    def assert_refused(self, message=None, **fields):
        with self.assertRaises(ledger_store.ConfigError) as refused:
            self.open_with(**fields)
        if message is not None:
            self.assertRegex(str(refused.exception), message)
        self.assertFalse(self.db.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_any_personal_aws_field_is_refused_on_the_work_boundary(self):
        cases = {
            "urls": {"urls": {"control": FUNCTION_URL, "read": FUNCTION_URL}},
            "roles": {"roles": {"controller": ARN}},
            "region": {"region": "ap-northeast-1"},
            "source_profile": {"source_profile": "default"},
            "session_name": {"session_name": "work-mac"},
            "role ARN under any key": {"notes": {"controller": ARN}},
            "function URL under any key": {"mirror": [FUNCTION_URL]},
            "AWS endpoint": {"endpoint": "https:" "//dynamodb.ap-northeast-1.amazonaws.com"},
        }
        for name, fields in cases.items():
            for backend in ("sqlite", "files"):
                with self.subTest(case=name, backend=backend):
                    self.assert_refused(backend=backend, **fields)

    def test_a_non_local_backend_is_refused_on_the_work_boundary(self):
        for backend in ("dynamodb", "dual", "remote", None):
            with self.subTest(backend=backend):
                self.assert_refused(backend=backend)

    def test_the_same_fields_open_on_the_personal_boundary(self):
        store = self.open_with(boundary="personal", backend="files", urls={"control": FUNCTION_URL},
                               roles={"controller": ARN}, region="ap-northeast-1")
        self.assertIsInstance(store, ledger_store.FileStore)

    def test_files_is_the_work_rollback_and_sqlite_opens_the_store(self):
        self.assertIsInstance(self.open_with(backend="files"), ledger_store.FileStore)
        self.assertFalse(self.db.exists())
        make_db(self.db)
        store = self.open_with()
        self.assertIsInstance(store, sqlite_store.SqliteStore)
        self.assertEqual(store.path, self.db)

    def test_a_missing_database_is_refused_and_never_created(self):
        """Review M4w N1: a config flipped to sqlite before ledger_import.py made the database
        must fail closed, not open a new empty ledger beside the host's file tasks."""
        self.assert_refused("does not exist; create it with ledger_import.py")
        self.assertFalse(self.db.parent.exists())
        self.db.parent.mkdir(mode=0o700)
        self.db.mkdir(mode=0o700)   # a directory where the file should be is not a database either
        with self.assertRaisesRegex(ledger_store.ConfigError, "does not exist"):
            self.open_with()

    def test_sqlite_needs_the_work_boundary_and_an_absolute_path(self):
        make_db(self.db)   # each refusal below is the guard's, not the missing-database check's
        cases = [({"boundary": "personal"}, "is for boundary \"work\""), ({"boundary": None}, "is for boundary \"work\""),
                 ({"boundary": "Work"}, "neither"), ({"path": "ledger.sqlite3"}, "needs an absolute"),
                 ({"path": None}, "needs an absolute"), ({"path": 7}, "needs an absolute")]
        for fields, message in cases:
            with self.subTest(fields=fields), self.assertRaisesRegex(ledger_store.ConfigError, message):
                self.open_with(**fields)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_a_relative_path_is_refused_even_where_it_names_a_database(self):
        """Review M4w N5 (mutant "relative sqlite path accepted"): from a 0700 cwd that holds ledger.sqlite3, a
        relative path would open it; the guard must refuse it first."""
        cwd = self.base / "cwd"
        cwd.mkdir(mode=0o700)
        make_db(cwd / "ledger.sqlite3")
        previous = os.getcwd()
        os.chdir(cwd)
        self.addCleanup(os.chdir, previous)
        with self.assertRaisesRegex(ledger_store.ConfigError, "needs an absolute"):
            self.open_with(path="ledger.sqlite3")

    def test_an_unknown_boundary_is_refused_whatever_the_backend(self):
        """Review M4w N5 (mutant "unknown boundary accepted"): every earlier case also had backend sqlite,
        which the next rule refuses; an unknown boundary on files must be refused by the boundary rule."""
        for boundary in ("Work", "team", ""):
            for backend in ("files", "dual"):
                with self.subTest(boundary=boundary, backend=backend):
                    self.assert_refused("neither \"personal\" nor \"work\"", boundary=boundary, backend=backend)

    def test_a_config_for_another_ledger_root_leaves_this_root_on_files(self):
        store = self.open_with(ledger_root=str(self.base / "elsewhere"))
        self.assertIsInstance(store, ledger_store.FileStore)
        self.assertFalse(self.db.exists())

    def test_root_config_that_disagrees_with_the_client_is_refused(self):
        make_db(self.db)   # so the refusal is the disagreement's, not the missing database's
        (self.root / "config.json").write_text('{"backend": "files"}')
        with self.assertRaisesRegex(ledger_store.ConfigError, "but the client config selects"):
            self.open_with()

    def test_a_database_below_a_group_accessible_directory_is_refused(self):
        """The store's directory mode check (design 4.3), on a database that exists: before review note N2 this was
        only caught by accident, through open() creating the file."""
        make_db(self.db)
        self.db.parent.chmod(0o750)
        self.addCleanup(self.db.parent.chmod, 0o700)
        with self.assertRaisesRegex(ledger_store.ConfigError, "must not be group or world accessible"):
            self.open_with()
        self.db.parent.chmod(0o700)
        self.assertIsInstance(self.open_with(), sqlite_store.SqliteStore)   # positive control

    def test_root_config_may_select_sqlite_under_the_same_guard(self):
        make_db(self.db)
        (self.root / "config.json").write_text(json.dumps(
            {"boundary": "work", "backend": "sqlite", "path": str(self.db)}))
        store = ledger_store.open(self.root, client_config=self.base / "absent.json")
        self.addCleanup(store.close)
        self.assertIsInstance(store, sqlite_store.SqliteStore)
        (self.root / "config.json").write_text(json.dumps(
            {"boundary": "work", "backend": "sqlite", "path": str(self.db), "roles": {"controller": ARN}}))
        with self.assertRaises(ledger_store.ConfigError):
            ledger_store.open(self.root, client_config=self.base / "absent.json")

    def test_an_unreadable_client_config_is_refused(self):
        for raw in ("{", "[1]"):
            self.path.write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(ledger_store.ConfigError):
                ledger_store.open(self.root, client_config=self.path)

    def test_the_cookbook_work_config_passes_the_guard(self):
        """The literal config cos-ledger-client renders for work-mac (cookbook default.rb, work_config)."""
        self.path.write_text(json.dumps({"schema": 1, "boundary": "work", "backend": "sqlite",
                                         "path": "~/.local/state/cos-ledger/ledger.sqlite3"}))
        config = ledger_store.read_client_config(self.path)
        self.assertEqual(ledger_store.aws_fields(config), [])
        # It names no ledger_root: the root is the host's ledger, here one the move has not reached yet.
        home = self.base / "home"
        (home / ".local/state/chief-of-staff").mkdir(parents=True, mode=0o700)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assertEqual(ledger_store.ledger_root_of(config), (home / ".local/state/chief-of-staff").resolve())


# What the cos-ledger-client cookbook renders on a work host whose node sets work_backend "sqlite": every byte of it.
COOKBOOK_SQLITE_CONFIG = """{
  "backend": "sqlite",
  "boundary": "work",
  "path": "~/.local/state/cos-ledger/ledger.sqlite3",
  "schema": 1
}
"""
COOKBOOK = SCRIPTS.parents[4] / "cos-ledger-client" / "default.rb"


class CookbookWorkHostTest(unittest.TestCase):
    """tasks.py as a work host runs it after the migration: the cookbook's config where the cookbook puts it, the
    ledger and the database at their default places under HOME, and no COS_ variable."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.home.chmod(0o700)
        self.root = self.home / ".local/state/chief-of-staff"
        self.root.mkdir(parents=True, mode=0o700)
        build_ledger(self.root)
        self.db = self.home / ".local/state/cos-ledger/ledger.sqlite3"
        for directory in (self.home / ".local", self.home / ".local/state", self.db.parent):
            directory.mkdir(exist_ok=True)
            directory.chmod(0o700)
        self.config = self.home / ".config/cos-ledger/config.json"
        self.config.parent.mkdir(parents=True, mode=0o700)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("COS_")}
        self.env["HOME"] = str(self.home)
        imported = self.script("ledger_import.py", "--from", str(self.root), "--to", "sqlite:" + str(self.db),
                               "--blobs", str(self.db.parent / "blobs"))
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.file = self.root / T1 / "task.json"
        self.before = self.file.read_bytes()
        self.config.write_text(COOKBOOK_SQLITE_CONFIG, encoding="utf-8")

    def script(self, name, *argv):
        return subprocess.run([sys.executable, str(SCRIPTS / name), *argv], env=self.env, capture_output=True,
                              text=True, timeout=120)

    def tasks(self, *argv):
        done = self.script("tasks.py", *argv)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_config_is_the_one_the_cookbook_writes(self):
        found = re.search(r"work_config = (\{.*?\})", COOKBOOK.read_text(encoding="utf-8"), re.DOTALL).group(1)
        rendered = json.loads(found.replace("work_backend", '"sqlite"').replace("=>", ":"))
        self.assertEqual(json.dumps(rendered, indent=2) + "\n", COOKBOOK_SQLITE_CONFIG)

    def test_a_task_write_reaches_the_database_and_is_read_back(self):
        saved = self.tasks("reported", T1, "--owner", OWNER, "--note", "told the owner")["task"]
        self.assertEqual(saved["last_report"]["note"], "told the owner")
        self.assertEqual(self.tasks("show", T1)["task"], saved)
        listed = {task["id"]: task for task in self.tasks("list", "--owner", OWNER, "--all")["tasks"]}
        self.assertEqual(sorted(listed), [T1, T2])
        self.assertEqual(listed[T1]["last_report"], saved["last_report"])
        store = sqlite_store.SqliteStore(self.db, ledger_store.FileStore(self.root))
        self.addCleanup(store.close)
        self.assertEqual(store.read_task(T1), saved)
        self.assertEqual(self.file.read_bytes(), self.before)   # the frozen file ledger is not written any more

    def new(self):
        receipt = self.root / "owner-request.json"
        receipt.write_text("{}", encoding="utf-8")
        done = self.script("tasks.py", "new", "--owner", OWNER, "--topic", "t", "--cwd", str(self.home), "--scope", "s",
                           "--acceptance", "a", "--linear-waiver", "w", "--owner-request-ref", str(receipt),
                           "--action-id", "act-2", "--quota-policy", "auto-v1", "--workspace-mode", "no_repository")
        self.assertEqual(done.returncode, 1, done.stdout)   # an empty receipt: refused by the command itself
        return json.loads(done.stderr)["error"]

    def test_new_gets_past_the_client_config(self):
        self.assertNotIn("config.json", self.new())
        self.config.write_text(COOKBOOK_SQLITE_CONFIG.replace('"sqlite"', '"dynamodb"'), encoding="utf-8")
        self.assertIn("config.json", self.new())   # the control: a config that no build runs stops it first

    def new_task(self, action):
        """`tasks.py new` with a real owner request for one action of the request "req-new"."""
        source, receipt = self.root / "request.txt", self.root / ("owner-request-%s.json" % action)
        source.write_text("A frozen controller brief.", encoding="utf-8")
        receipt.write_text(json.dumps({
            "schema": "owner-request-v1", "controller_owner": OWNER, "request_key": "req-new", "action_id": action,
            "source_kind": "controller-brief", "source_path": str(source), "source_locator": "whole-file",
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}), encoding="utf-8")
        return self.tasks("new", "--owner", OWNER, "--topic", "t", "--cwd", str(self.home), "--scope", "s",
                          "--acceptance", "a", "--linear-waiver", "w", "--owner-request-ref", str(receipt),
                          "--action-id", action, "--quota-policy", "auto-v1", "--workspace-mode", "no_repository")

    def test_new_creates_tasks_whose_files_stay_under_the_ledger_root(self):
        """The record goes to the database. The task's directory and the lineage chain are files of this host."""
        made = [self.new_task("act-new") for _ in range(2)]
        first, second = (item["task"] for item in made)
        for item in made:
            directory = Path(item["directory"])
            self.assertEqual(directory, self.root.resolve() / item["task"]["id"])
            self.assertEqual([path.name for path in directory.iterdir()], ["owner-request.json"])
            self.assertEqual(self.tasks("show", item["task"]["id"])["task"], item["task"])
        # The second task read the first one's chain and went on from it.
        self.assertEqual(second["lineage"]["members"], [first["id"]])
        lines = [json.loads(line) for path in (self.root / ".quota-lineage").glob("*.jsonl")
                 for line in path.read_text(encoding="utf-8").splitlines()]
        chain = [line for line in lines if line["event"]["request_key"] == "req-new"]
        self.assertEqual([(line["event"]["kind"], line["event"]["task_id"]) for line in chain],
                         [("member", first["id"]), ("member", second["id"])])
        self.assertEqual([line["sha256"] for line in chain],
                         [first["lineage"]["index_head"], second["lineage"]["index_head"]])

    def python(self, code, *argv):
        done = subprocess.run([sys.executable, "-c", "import json, sys, tasks\nfrom pathlib import Path\n" + code, *argv],
                              env=self.env, cwd=str(SCRIPTS), capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_chain_of_an_imported_request_is_read(self):
        chain = self.root / ".quota-lineage" / (model.lineage_origin_key(ORIGIN) + ".jsonl")
        heads = [json.loads(line)["sha256"] for line in chain.read_text(encoding="utf-8").splitlines()]
        code = "print(json.dumps(tasks.read_lineage_index(Path(sys.argv[1]), json.loads(sys.argv[2]))['heads']))"
        self.assertEqual(self.python(code, str(self.root), json.dumps(ORIGIN)), heads)

    def test_a_worker_record_comes_from_the_database_not_from_a_frozen_file(self):
        """retirable must not judge a worker by the task.json that the import left behind."""
        saved = self.tasks("reported", T1, "--owner", OWNER, "--note", "told the owner")["task"]
        self.assertNotEqual(json.loads(self.file.read_text(encoding="utf-8"))["last_report"], saved["last_report"])
        code = ("print(json.dumps([tasks.worker_ledger_record({'argv': ['env', 'COS_WORKER_TASK_ID=' + task,\n"
                "    'COS_STATE_DIR=' + sys.argv[1], 'claude']}) for task in sys.argv[2:]], default=str))")
        found, missing = self.python(code, str(self.root), T1, "f" * 16)
        self.assertEqual((found["task"], missing), (saved, None))

    def test_the_client_commands_have_nothing_to_send(self):
        for argv, expected in ((("doctor",), {"ok": True, "backend": "sqlite", "boundary": "work"}),
                               (("drain",), {"sent": 0, "left": 0, "stopped": None})):
            with self.subTest(command=argv[0]):
                done = self.script("ledger_client.py", *argv)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                answer = json.loads(done.stdout)
                self.assertEqual({key: answer[key] for key in expected}, expected)


class MigratedLedger:
    """Design 4.5 on a small ledger built like tasks.py writes it: the host's file ledger, its frozen copy,
    ledger_import.py into the SQLite file, then the client config flipped to sqlite and the seam opened."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.base.chmod(0o700)
        self.root = self.base / "chief-of-staff"           # the host's file ledger
        self.root.mkdir(mode=0o700)
        build_ledger(self.root)
        self.frozen = self.base / "chief-of-staff.pre-sqlite"   # step 2: the frozen copy
        shutil.copytree(self.root, self.frozen, symlinks=True)
        self.client = self.base / "cos-ledger"              # ~/.local/state/cos-ledger
        self.client.mkdir(mode=0o700)
        self.db = self.client / "ledger.sqlite3"
        self.blobs = self.client / "blobs"
        result = subprocess.run([sys.executable, str(SCRIPTS / "ledger_import.py"), "--from", str(self.frozen),
                                 "--to", "sqlite:" + str(self.db), "--blobs", str(self.blobs)],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)   # step 3
        self.config = write_config(self.base / "config.json", self.root, self.db)   # step 5: the flip
        with client_config(self.config):
            self.store = ledger_store.open(self.root)
        self.addCleanup(self.store.close)
        self.work = self.base / "checks"
        self.work.mkdir(mode=0o700)


class WorkProMigrationTest(MigratedLedger, unittest.TestCase):
    """C1-C10 and C13 on the store the seam opened after the migration."""

    def test_the_seam_opens_the_imported_store(self):
        self.assertIsInstance(self.store, sqlite_store.SqliteStore)
        self.assertEqual(self.store.task_names(), [T1, T2])
        for task_id in (T1, T2):
            self.assertEqual(self.store.read_task_bytes(task_id), (self.frozen / task_id / "task.json").read_bytes())
        self.assertEqual(self.store.inbox_names(T1), ["1-100-aa.json"])

    def test_c1_to_c10_pass_on_the_sqlite_backend_without_network(self):
        with no_network():
            report = conservation.run_all(self.frozen, self.store.items, self.blobs, self.work / "runs")
        checks = {check["check"]: check for check in report["checks"]}
        self.assertEqual([name.split()[0] for name in checks], [f"C{n}" for n in range(1, 11)])
        self.assertEqual({name: c["failures"] for name, c in checks.items() if not c["pass"]}, {})
        self.assertEqual(checks["C1 census"]["with_head"], 2)
        self.assertEqual(checks["C4 worker facts"]["messages"], 2)
        self.assertEqual(checks["C9 idempotency"]["second_run_added"], 0)

    def test_each_negative_control_fails_its_check(self):
        with no_network():
            outcomes = conservation.negative_controls(self.frozen, str(self.db), self.blobs, self.work / "neg")
        self.assertEqual([o["control"].split()[0] for o in outcomes], [f"C{n}" for n in range(1, 11)])
        self.assertEqual([o["control"] for o in outcomes if not o["failed_as_required"]], [])

    def doctor(self, *extra):
        state = self.base / "client-state"
        state.mkdir(mode=0o700, exist_ok=True)
        result = subprocess.run([sys.executable, str(SCRIPTS / "sqlite_store.py"), "doctor", "--config",
                                 str(self.config), "--root", str(self.root), "--state", str(state), *extra],
                                capture_output=True, text=True, timeout=60, env={"PATH": os.environ.get("PATH", ""),
                                                                                 "HOME": str(self.base)})
        return result.returncode, json.loads(result.stdout)

    def test_c13_doctor_reports_a_local_work_ledger(self):
        status, report = self.doctor()
        self.assertEqual(status, 0, report)
        self.assertEqual((report["backend"], report["boundary"], report["store"]), ("sqlite", "work", "SqliteStore"))
        self.assertEqual((report["aws_fields"], report["creds_dir"], report["network_modules"]), ([], False, []))
        self.assertEqual((report["integrity"], report["tasks"]), ("ok", 2))

    def test_c13_doctor_fails_on_a_creds_directory_or_an_aws_field(self):
        (self.base / "client-state" / "creds").mkdir(parents=True)
        status, report = self.doctor()
        self.assertEqual((status, report["ok"], report["creds_dir"]), (1, False, True))
        write_config(self.config, self.root, self.db, region="ap-northeast-1")
        status, report = self.doctor()
        self.assertEqual((status, report["ok"], report["aws_fields"]), (1, False, ["region"]))
        self.assertNotIn("store", report)

    def test_c13_doctor_fails_when_the_integrity_check_does(self):
        """Review M4w N5 (mutant "doctor ignores integrity"): a store whose PRAGMA integrity_check reports damage
        is not ok, everything else being clean. In-process, with network_modules() pinned to [] (this test
        process has socket loaded); the unpatched run is the positive control."""
        state = self.base / "client-state"
        state.mkdir(mode=0o700, exist_ok=True)
        real_open = ledger_store.open

        class Damaged:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                if sql.strip().upper() == "PRAGMA INTEGRITY_CHECK":
                    return self.connection.execute("SELECT '*** in database main *** Page 3: btree damaged'")
                return self.connection.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        def damaged_open(*args, **kwargs):
            store = real_open(*args, **kwargs)
            store.items.connection = Damaged(store.items.connection)
            return store

        with mock.patch.object(sqlite_store, "network_modules", return_value=[]):
            clean = sqlite_store.doctor(self.config, self.root, state)
            with mock.patch.object(ledger_store, "open", damaged_open):
                damaged = sqlite_store.doctor(self.config, self.root, state)
        self.assertEqual((clean["ok"], clean["integrity"]), (True, "ok"))
        self.assertFalse(damaged["ok"])
        self.assertIn("btree damaged", damaged["integrity"])

    def test_c13_the_network_probe_sees_a_module_that_does_load_one(self):
        """Positive control for network_modules(): the personal client's credentials module loads socket."""
        program = ("import sys; sys.path.insert(0, sys.argv[1]); import sqlite_store, aws_creds; "
                   "print(sqlite_store.network_modules())")
        result = subprocess.run([sys.executable, "-c", program, str(SCRIPTS)], capture_output=True, text=True,
                                timeout=60)
        self.assertIn("socket", result.stdout)


def run_script(*argv):
    return subprocess.run([sys.executable, *map(str, argv)], capture_output=True, text=True, timeout=120)


class ExportRoundTripTest(MigratedLedger, unittest.TestCase):
    """Rollback (design 4.5, C10): writes made through the seam survive sqlite -> files -> sqlite."""

    def write_through_the_seam(self):
        task = self.store.read_task(T1)
        task["history"].append({"at": "2026-12-11T00:05:00+00:00", "state": "needs-user", "note": "asked on work-mac",
                                "evidence": []})
        task.update(report_pending=False, updated_at="2026-12-11T00:05:00+00:00")
        self.store.save_task(task)
        self.store.save_task(new_task(T3))
        self.store.ack_inbox(T1, "1-100-aa.json")
        self.store.append_journal("2026-12-08.md", "- 03:00 three\n")
        self.store.append_journal("2026-12-11.md", "- 09:00 on sqlite\n")
        self.store.save_records("linear-projects.json", {"P-1": {"name": "ledger"}})
        self.store.skills_record(task["owner"], skills_record(T1, 1))

    def test_every_task_survives_export_and_reimport(self):
        self.write_through_the_seam()
        exported = self.base / "exported"
        result = run_script(SCRIPTS / "ledger_export.py", "--from", "sqlite:" + str(self.db), "--to",
                            "files:" + str(exported), "--blobs", self.blobs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["tasks"], 3)
        # The files a rollback hands back (COS_STATE_DIR=<exported>) hold the seam's writes.
        self.assertEqual(json.loads((exported / T3 / "task.json").read_text())["topic"], "made on work-mac")
        self.assertEqual(json.loads((exported / T1 / "task.json").read_text())["history"][-1]["note"], "asked on work-mac")
        self.assertTrue((exported / T1 / "inbox" / "read" / "1-100-aa.json").is_file())
        self.assertFalse((exported / T1 / "inbox" / "1-100-aa.json").exists())
        self.assertEqual((exported / "journal" / "2026-12-08.md").read_text(), "- 01:00 one\n- 02:00 two\n- 03:00 three\n")
        self.assertEqual((exported / "journal" / "2026-12-11.md").read_text(), "- 09:00 on sqlite\n")
        self.assertEqual(json.loads((exported / "linear-projects.json").read_text()), {"P-1": {"name": "ledger"}})
        # ... and back into a fresh SQLite file, opened through the seam for another root.
        again = self.base / "again"
        again.mkdir(mode=0o700)
        result = run_script(SCRIPTS / "ledger_import.py", "--from", exported, "--to",
                            "sqlite:" + str(again / "ledger.sqlite3"), "--blobs", again / "blobs")
        self.assertEqual(result.returncode, 0, result.stderr)
        root = self.base / "root-again"
        root.mkdir(mode=0o700)
        config = write_config(self.base / "again.json", root, again / "ledger.sqlite3")
        second = ledger_store.open(root, client_config=config)
        self.addCleanup(second.close)
        self.assertEqual(second.task_names(), [T1, T2, T3])
        for task_id in (T1, T2, T3):
            with self.subTest(task=task_id):
                self.assertEqual(second.read_task_bytes(task_id), self.store.read_task_bytes(task_id))
        self.assertEqual(second.inbox_names(T1), [])
        self.assertEqual(second.read_records("linear-projects.json"), {"P-1": {"name": "ledger"}})
        self.assertEqual(second.skills_records("2026-12"), {"records": [skills_record(T1, 1)], "next": None})
        # A second export of the re-imported store is the same file tree, byte for byte.
        twice = self.base / "exported-twice"
        result = run_script(SCRIPTS / "ledger_export.py", "--from", "sqlite:" + str(again / "ledger.sqlite3"),
                            "--to", "files:" + str(twice), "--blobs", again / "blobs")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(conservation.tree(twice), conservation.tree(exported))

    def test_the_exported_files_are_a_files_ledger_again(self):
        """Rollback by config: the client config back on files leaves the root on FileStore, and tasks.py
        reads the exported directory as its ledger."""
        self.write_through_the_seam()
        exported = self.base / "exported"
        self.assertEqual(run_script(SCRIPTS / "ledger_export.py", "--from", "sqlite:" + str(self.db), "--to",
                                    "files:" + str(exported), "--blobs", self.blobs).returncode, 0)
        write_config(self.config, self.root, self.db, backend="files")
        self.assertIsInstance(ledger_store.open(self.root, client_config=self.config), ledger_store.FileStore)
        files = ledger_store.open(exported, client_config=self.config)
        self.assertIsInstance(files, ledger_store.FileStore)
        self.assertEqual([t["id"] for t in files.iter_tasks()], [T1, T2, T3])
        self.assertEqual(files.read_task(T3), self.store.read_task(T3))
        env = dict(os.environ, COS_STATE_DIR=str(exported), COS_LEDGER_CONFIG=str(self.base / "absent.json"),
                   PYTHONDONTWRITEBYTECODE="1")
        shown = subprocess.run([sys.executable, str(SCRIPTS / "tasks.py"), "show", T3], env=env, capture_output=True,
                               text=True, timeout=60)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["task"]["topic"], "made on work-mac")


if __name__ == "__main__":
    unittest.main()
