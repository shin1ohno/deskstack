"""The store of a ledger whose service is authoritative (remote_store.py; M9 plan d6f96c738c684dad sections 2, 3, T3).

Every case opens the store through ledger_store.open() with a client config whose transport is inproc: signed requests
answered in this process by lambda_handler over a SQLite store. No case reaches a real service. `Host` is one machine:
its own ledger root and client state, over a service that several hosts may share.

The cases check the selection (a live config is refused), the order of a save (commit, then export), what each stop
in between leaves behind, the compare-and-swap, a service that fell back, the time limits, the lease, and which
FileStore methods stay with the files.
test_ledger_freshness.py checks the lists; RemoteStoreContract in test_ledger_store_contract.py the shared contract.
"""

import contextlib
import inspect
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import ledger_client
import ledger_model as model
import ledger_store
import remote_store
from test_ledger_import import skills_record

A, B, C = "a" * 16, "b" * 16, "c" * 16
OWNER, OTHER = "hc:default#t1", "hc:default#t2"
URLS = {name: "https://" + name[0] * 32 + ".lambda-url.ap-northeast-1.on.aws/" for name in ("control", "read", "work")}
ROLES = {name: f"arn:aws:iam::123456789012:role/cos-ledger-{name}" for name in ("controller", "reader", "worker")}
LIVE = {"schema": 1, "boundary": "personal", "backend": "remote", "region": "ap-northeast-1", "urls": URLS,
        "roles": ROLES, "source_profile": "test", "session_name": "lab-dev"}


from test_site import FIXTURE_WORK_HOSTS, use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def new_task(task_id, owner=OWNER, **fields):
    return {"id": task_id, "owner": owner, "topic": "Topic é", "state": "queued", "attempts": [],
            "history": [{"at": "2026-12-20T00:00:00+00:00", "state": "queued", "note": "Task created", "evidence": []}],
            "report_pending": False, "created_at": "2026-12-20T00:00:00+00:00",
            "updated_at": "2026-12-20T00:00:00+00:00", **fields}


def noted(task, note, **fields):
    """task changed in place as a tasks.py command changes it: a history line and perhaps some fields."""
    task.update(fields)
    task["history"].append({"at": task["updated_at"], "state": task["state"], "note": note, "evidence": []})
    return task


def notes(task):
    return [line["note"] for line in task["history"]]


class Host:
    """One machine with a remote-inproc client config."""

    def __init__(self, base, name="one", service=None):
        self.base = Path(base) / name
        self.base.mkdir(mode=0o700)
        self.root, self.state = self.base / "state", self.base / "client-state"
        self.root.mkdir(mode=0o700)
        self.config, self.down = self.base / "client-config.json", self.base / "down"
        self.service = Path(service or self.base / "service.sqlite3")
        self.config.write_text(json.dumps({**LIVE, "transport": "inproc", "inproc_store": str(self.service),
                                           "inproc_fail": str(self.down), "ledger_root": str(self.root)}))
        self.opened = 0

    def env(self):
        return mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.config), "COS_LEDGER_STATE": str(self.state)})

    def open(self):
        """A store as a new process has it: nothing remembered but what is on disk."""
        self.opened += 1
        os.utime(self.config, ns=(self.opened, self.opened))   # ledger_store keeps one store per config version
        with self.env():
            store = ledger_store.open(self.root)
            getattr(store, "remote", None)   # the in-process service is opened under this environment
        return store

    def exported(self, task_id):
        return json.loads((self.root / task_id / "task.json").read_text(encoding="utf-8"))


class Wire:
    """store.remote with every request recorded, and `after`/`before` hooks {op: function} around them."""

    def __init__(self, store, before=None, after=None):
        self.inner, self.sent = store.remote, []
        self.before, self.after = dict(before or {}), dict(after or {})
        original = self.inner.call

        def call(function, op, *, deadline=None, **arguments):
            name = arguments["command"]["type"] if op == "submit" else op
            self.sent.append((name, arguments))
            for hooks, when in ((self.before, "before"), (self.after, "after")):
                if when == "after":
                    answer = original(function, op, deadline=deadline, **arguments)
                if name in hooks:
                    hooks[name]()
            return answer
        self.inner.call = call

    def ops(self):
        return [name for name, _arguments in self.sent]

    def arguments(self, name):
        return [arguments for op, arguments in self.sent if op == name]


def lose(times=1):
    """A hook that loses the answer of a request (or, as a before hook, the request) `times` times."""
    left = [times]

    def hook():
        if left[0]:
            left[0] -= 1
            raise model.Unavailable("network", "lost in the test")
    return hook


class RemoteCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.one = Host(self.base, "one")

    def second_host(self):
        return Host(self.base, "two", service=self.one.service)

    def saved(self, *tasks):
        store = self.one.open()
        for task in tasks:
            store.save_task(task)
        return store

    def backup(self, store):
        """The service's table as it is now; calling the result restores it."""
        table, copy = store.remote.store.connection, sqlite3.connect(":memory:")
        self.addCleanup(copy.close)
        table.backup(copy)
        return lambda: copy.backup(table)

    @contextlib.contextmanager
    def refused_as_regressed(self):
        """The block fails with seq_regressed and leaves one's export of A as it was."""
        export = self.one.root / A / "task.json"
        before = export.read_bytes()
        with self.assertRaisesRegex(ValueError, "seq_regressed"):
            yield
        self.assertEqual(export.read_bytes(), before)


class SelectionTest(RemoteCase):
    def test_a_live_config_with_backend_remote_is_refused(self):
        """Only the test transport may select the backend: the authority flip is a change of its own."""
        with self.one.env():
            self.assertEqual(ledger_store.open(self.one.root).backend, "remote")
            inproc = json.loads(self.one.config.read_text())
            for name, config in {"no transport": LIVE, "another transport": {**inproc, "transport": "https"},
                                 "boundary work": {**inproc, "boundary": "work"},
                                 "no boundary": {name: value for name, value in inproc.items() if name != "boundary"},
                                 }.items():
                self.one.config.write_text(json.dumps({**config, "ledger_root": str(self.one.root)}))
                with self.subTest(name), self.assertRaises(ledger_store.ConfigError):
                    ledger_store.open(self.one.root)
        self.assertEqual(list(self.one.root.iterdir()), [])

    def test_the_default_config_path_never_selects_the_backend(self):
        """The path every host's real config has is refused also with the test transport."""
        home = self.base / "home"
        path = home / ".config" / "cos-ledger" / "config.json"
        path.parent.mkdir(parents=True)
        path.write_text(self.one.config.read_text())
        for named in ("", str(path)):
            with self.subTest(named), mock.patch.dict(os.environ, {"HOME": str(home), "COS_LEDGER_CONFIG": named}):
                with self.assertRaises(ledger_store.ConfigError):
                    ledger_store.open(self.one.root)

    def test_the_default_ledger_root_is_refused(self):
        """Where every host's real ledger is: a test config that names no ledger_root means that one."""
        home = self.base / "home"
        root = home / ".local" / "state" / "chief-of-staff"
        root.mkdir(parents=True)
        inproc = json.loads(self.one.config.read_text())
        del inproc["ledger_root"]
        with self.one.env(), mock.patch.dict(os.environ, {"HOME": str(home)}):
            os.environ.pop("COS_STATE_DIR", None)
            for name, config in {"no ledger_root": inproc, "an empty one": {**inproc, "ledger_root": ""},
                                 "named": {**inproc, "ledger_root": str(root)}}.items():
                self.one.config.write_text(json.dumps(config))
                with self.subTest(name), self.assertRaises(ledger_store.ConfigError):
                    ledger_store.open()
        self.assertEqual(list(root.iterdir()), [])

    def test_another_root_stays_on_its_files(self):
        other = self.base / "other"
        other.mkdir()
        with self.one.env():
            self.assertIs(type(ledger_store.open(other)), ledger_store.FileStore)

    def test_a_root_that_names_files_itself_is_refused(self):
        (self.one.root / "config.json").write_text('{"backend": "files"}')
        with self.one.env(), self.assertRaises(ledger_store.ConfigError):
            ledger_store.open(self.one.root)

    def test_every_filestore_method_is_assigned_to_the_service_or_the_files(self):
        """A method added to FileStore must be placed here: inherited, it would read an export as if it decided."""
        store = self.one.open()
        files = {"lock_exists", "shared_lock", "try_prune_lock", "task_path", "task_dir", "entry_dir", "repair_index",
                 "task_dirs", "task_names", "has_task", "read_task_bytes", "read_task_text", "has_artifact",
                 "write_artifact_text", "read_records", "save_records", "root_path", "read_root_text",
                 "replace_root_text", "append_journal", "inbox", "ack_inbox", "inbox_names", "read_inbox_file",
                 "watcher_path", "read_watcher", "read_watcher_bytes", "write_watcher", "remove_watcher",
                 "append_watcher", "lineage_dir"}
        public = {name for name, _ in inspect.getmembers(ledger_store.FileStore, inspect.isfunction)
                  if not name.startswith("_")}
        own = {name for name in public if getattr(type(store), name) is not getattr(ledger_store.FileStore, name)}
        self.assertEqual(own, {"lock", "read_task", "save_task", "iter_tasks", "owner_tasks"})
        self.assertEqual(public - own, files)


class SaveTest(RemoteCase):
    def test_a_save_commits_then_exports_the_bytes_filestore_writes(self):
        store = self.one.open()
        unexported = []
        Wire(store, after={"save": lambda: unexported.append(not (self.one.root / A).exists())})
        store.save_task(new_task(A))
        task = noted(store.read_task(A), "asked", state="needs-user")
        store.save_task(task)
        self.assertEqual(unexported[0], True)
        self.assertEqual((self.one.root / A / "task.json").read_bytes(), model.render_task(task))
        self.assertEqual(self.second_host().open().read_task(A), task)

    def test_a_write_fails_closed_when_the_service_is_down(self):
        store = self.saved(new_task(A))
        task = noted(store.read_task(A), "asked", state="needs-user")
        before = (self.one.root / A / "task.json").read_bytes()
        self.one.down.write_text("503")
        with self.assertRaises(OSError):
            store.save_task(task)
        with self.assertRaises(OSError):
            store.save_task(new_task(B))
        with self.assertRaises(OSError) as caught:   # nor does the read before a write turn to the file
            store.read_task(A)
        self.assertNotIsInstance(caught.exception, FileNotFoundError)
        self.assertEqual((self.one.root / A / "task.json").read_bytes(), before)
        self.assertFalse((self.one.root / B).exists())
        self.one.down.unlink()
        store.save_task(task)   # nothing was committed meanwhile, so the same save still applies
        self.assertEqual(self.one.exported(A)["state"], "needs-user")

    def test_a_write_in_between_is_a_conflict_and_leaves_the_export(self):
        self.saved(new_task(A))
        first, second = self.one.open(), self.one.open()
        mine, theirs = first.read_task(A), second.read_task(A)
        second.save_task(noted(theirs, "theirs"))
        with self.assertRaises(ValueError) as caught:
            first.save_task(noted(mine, "mine"))
        self.assertEqual(caught.exception.reason, "conflict")
        self.assertEqual(notes(self.one.exported(A)), ["Task created", "theirs"])
        first.save_task(noted(first.read_task(A), "mine"))
        self.assertEqual(notes(self.one.exported(A)), ["Task created", "theirs", "mine"])

    def test_a_record_read_before_a_newer_read_keeps_its_own_seq(self):
        """Reading again must not make an older record in hand saveable over what was written in between."""
        self.saved(new_task(A))
        store = self.one.open()
        old = store.read_task(A)
        other = self.one.open()
        other.save_task(noted(other.read_task(A), "theirs"))
        store.read_task(A)
        for name, record in {"the record": old, "a plain copy": json.loads(json.dumps(old))}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                store.save_task(noted(record, "mine"))
        self.assertEqual(notes(self.one.open().read_task(A)), ["Task created", "theirs"])

    def test_a_plain_dict_is_saved_on_the_first_read_not_the_last(self):
        """The field changed in between has no history line, so only the seq can tell."""
        self.saved(new_task(A))
        store = self.one.open()
        mine = json.loads(json.dumps(store.read_task(A)))
        other = self.one.open()
        theirs = other.read_task(A)
        theirs["topic"] = "theirs"
        other.save_task(theirs)
        store.read_task(A)
        mine["report_pending"] = True
        with self.assertRaises(ValueError) as caught:
            store.save_task(mine)
        self.assertEqual(getattr(caught.exception, "reason", None), "conflict")
        self.assertEqual(self.one.open().read_task(A)["topic"], "theirs")

    def test_an_unchanged_save_conflicts_with_a_write_in_between(self):
        self.saved(new_task(A))
        mine, other = self.one.open(), self.one.open()
        task = mine.read_task(A)
        other.save_task(noted(other.read_task(A), "theirs"))
        with mine.lock(), self.assertRaises(ValueError) as caught:
            mine.save_task(task)
        self.assertEqual((caught.exception.reason, caught.exception.current_seq),
                         ("conflict", other.remote.record(A)["seq"]))
        self.assertEqual(notes(self.one.exported(A)), ["Task created", "theirs"])

    def test_an_unchanged_save_fails_when_the_service_is_down(self):
        self.saved(new_task(A))
        store = self.one.open()
        task = store.read_task(A)
        export = self.one.root / A / "task.json"
        export.write_text("{}")   # what a save would replace
        self.one.down.write_text("503")
        with store.lock(), self.assertRaises(OSError):
            store.save_task(task)
        self.assertEqual(export.read_text(), "{}")

    def test_an_unchanged_save_commits_nothing_and_exports_what_the_service_confirmed(self):
        store = self.saved(new_task(A))
        Wire(store, after={"save": lose(99)})
        with self.assertRaises(OSError):
            store.save_task(noted(store.read_task(A), "committed"))
        later = self.one.open()
        task = later.read_task(A)
        wire = Wire(later)
        later.save_task(task)
        self.assertNotIn("save", wire.ops())
        self.assertEqual(notes(self.one.exported(A)), ["Task created", "committed"])

    def test_a_slower_save_does_not_put_an_older_export_back(self):
        self.saved(new_task(A))
        slow, fast = self.one.open(), self.one.open()
        Wire(slow, after={"save": lambda: fast.save_task(noted(fast.read_task(A), "second"))})
        slow.save_task(noted(slow.read_task(A), "first"))
        self.assertEqual(notes(self.one.exported(A)), ["Task created", "first", "second"])

    def test_a_task_that_exists_is_not_created_again(self):
        self.saved(new_task(A))
        with self.assertRaises(ValueError):
            self.one.open().save_task(new_task(A, topic="another"))
        self.assertEqual(self.one.exported(A)["topic"], "Topic é")

    def test_one_record_can_be_saved_repeatedly(self):
        store = self.saved(new_task(A))
        task = store.read_task(A)
        for index in range(3):
            store.save_task(noted(task, f"step {index}"))
        self.assertEqual(notes(self.one.open().read_task(A)), ["Task created", "step 0", "step 1", "step 2"])

    def test_a_lost_answer_is_asked_for_again_with_the_same_request(self):
        store = self.saved(new_task(A))
        wire = Wire(store, after={"save": lose()})
        store.save_task(noted(store.read_task(A), "once"))
        sent = [arguments["command"] for arguments in wire.arguments("save")]
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(notes(self.one.open().read_task(A)), ["Task created", "once"])
        self.assertEqual(notes(self.one.exported(A)), ["Task created", "once"])

    def test_the_next_command_repairs_an_export_that_a_stop_left_behind(self):
        """Committed, but the process ended before the answer or before the export."""
        store = self.saved(new_task(A))
        Wire(store, after={"save": lose(99)})
        with self.assertRaises(OSError):
            store.save_task(noted(store.read_task(A), "committed"))
        self.assertEqual(notes(self.one.exported(A)), ["Task created"])
        later = self.one.open()
        self.assertEqual(notes(later.read_task(A)), ["Task created", "committed"])
        self.assertEqual(notes(self.one.exported(A)), ["Task created"])   # a reader without the lock writes nothing
        with later.lock():
            task = later.read_task(A)
        self.assertEqual((self.one.root / A / "task.json").read_bytes(), model.render_task(task))

    def test_a_secret_is_refused_before_anything_is_written(self):
        store = self.one.open()
        with self.assertRaises(ValueError):
            store.save_task(new_task(A, topic="AKIA" + "ABCDEFGHIJKLMNOP"))
        self.assertFalse((self.one.root / A).exists())

    def test_a_record_that_does_not_match_its_digest_is_not_used(self):
        store = self.saved(new_task(A))
        record = store.remote.record
        store.remote.record = lambda *args, **kwargs: {**record(*args, **kwargs), "sha256": "0" * 64}
        with self.assertRaises(OSError):
            store.read_task(A)

    def test_one_record_of_125_events_is_read_within_the_limit(self):
        """Plan T3: the read before a write may take 5 s; the longest history on lab-dev has 124 lines."""
        store = self.saved(new_task(A))
        task = store.read_task(A)
        for index in range(124):
            store.save_task(noted(task, f"line {index} " + "x" * 400))
        fresh = self.one.open()
        self.assertGreaterEqual(fresh.remote.record(A)["seq"], 125)
        started = time.monotonic()
        read = fresh.read_task(A)
        seconds = time.monotonic() - started
        print(f"read_task of {len(read['history'])} history lines: {seconds * 1000:.0f} ms")
        self.assertEqual(len(read["history"]), 125)
        self.assertLess(seconds, 5.0)


class FellBackTest(RemoteCase):
    """The service lost writes that it had served: its table was restored, or another one is behind the same name.
    The lists are in test_ledger_freshness.py."""

    def setUp(self):
        super().setUp()
        self.writer = self.saved(new_task(A))
        self.restore = self.backup(self.writer)
        for note in ("second", "third"):
            self.writer.save_task(noted(self.writer.read_task(A), note))

    def test_a_read_stops_at_a_service_behind_what_a_list_has_shown(self):
        self.one.open().live_tasks(OWNER)
        self.restore()
        for attempt in range(2):   # and it stays an error
            store = self.one.open()
            with self.subTest(attempt), self.refused_as_regressed(), store.lock():
                store.read_task(A)

    def test_a_read_stops_at_a_service_behind_this_hosts_own_save(self):
        self.restore()
        store = self.one.open()
        with self.refused_as_regressed(), store.lock():
            store.read_task(A)

    def test_a_read_stops_at_a_service_behind_a_read_of_another_process(self):
        two = self.second_host()
        two.open().read_task(A)
        self.restore()
        with self.refused_as_regressed():
            two.open().read_task(A)

    def test_a_read_stops_at_a_service_behind_the_last_read_of_this_process(self):
        """Ahead of the first read, but behind the last one."""
        reader = self.second_host().open()
        self.restore()
        self.assertEqual(notes(reader.read_task(A)), ["Task created"])
        writer = self.second_host_writer()
        writer.save_task(noted(writer.read_task(A), "again"))
        at_two = self.backup(writer)
        writer.save_task(noted(writer.read_task(A), "and again"))
        self.assertEqual(notes(reader.read_task(A)), ["Task created", "again", "and again"])
        at_two()
        with self.refused_as_regressed():
            reader.read_task(A)

    def second_host_writer(self):
        """A host that has seen nothing of the lost writes and takes the lease."""
        store = Host(self.base, "three", service=self.one.service).open()
        store.claim_lease(OWNER, 1)
        return store

    def test_a_task_that_vanished_is_not_reported_as_unknown(self):
        gone = self.backup(self.writer)
        self.writer.save_task(new_task(B))
        gone()
        with self.assertRaisesRegex(ValueError, "seq_regressed"):
            self.one.open().read_task(B)
        with self.assertRaises(FileNotFoundError):   # one that nobody has seen still is
            self.one.open().read_task(C)

    def test_an_unchanged_save_stops_at_a_service_that_fell_back(self):
        store = self.one.open()
        task = store.read_task(A)
        self.restore()
        with self.refused_as_regressed(), store.lock():
            store.save_task(task)

    def test_a_save_on_a_read_from_before_the_loss_is_refused(self):
        """The service is back at the seq of that read, and the lost change left no history line in the export."""
        early = self.one.open()
        task = early.read_task(A)
        restore = self.backup(self.writer)
        lost = self.writer.read_task(A)
        lost["topic"] = "lost by the restore"
        self.writer.save_task(lost)
        restore()
        with self.refused_as_regressed():
            early.save_task(noted(task, "on the old state"))
        self.assertEqual(notes(self.second_host().open().read_task(A)), ["Task created", "second", "third"])

    def test_a_task_that_vanished_is_not_created_again(self):
        gone = self.backup(self.writer)
        self.writer.save_task(new_task(B))
        gone()
        (self.one.root / B / "task.json").unlink()
        with self.assertRaisesRegex(ValueError, "seq_regressed"):
            self.one.open().save_task(new_task(B))
        with self.assertRaises(FileNotFoundError):
            self.second_host().open().read_task(B)

    def test_an_export_with_lines_the_service_lacks_is_not_replaced(self):
        """Also by a process that knows no seq, because the client state is new."""
        self.restore()
        self.one.state = self.base / "new-client-state"
        store = self.one.open()
        with self.refused_as_regressed(), store.lock():
            store.read_task(A)
        task = store.read_task(A)   # without the lock nothing is exported
        with self.refused_as_regressed():
            store.save_task(task)
        with self.refused_as_regressed():
            store.save_task(noted(task, "on the old state"))
        self.assertEqual(notes(self.one.open().read_task(A)), ["Task created"])

    def test_a_write_during_a_read_is_no_regression(self):
        """Another process commits after the service has answered and before the answer is used."""
        reader, other = self.one.open(), self.one.open()
        once = [lambda: other.save_task(noted(other.read_task(A), "meanwhile"))]
        Wire(reader, after={"record": lambda: once and once.pop()()})
        self.assertEqual(notes(reader.read_task(A)), ["Task created", "second", "third"])
        self.assertEqual(notes(reader.read_task(A)), ["Task created", "second", "third", "meanwhile"])


class TimeLimitTest(RemoteCase):
    def test_the_read_before_a_write_gives_up_after_5_seconds(self):
        """Plan T3. The clock is the store's; a request that gets no answer takes all the time it is given."""
        store, now = self.saved(new_task(A)), [0.0]

        def silent(_task_id, deadline):
            now[0] = deadline
            raise model.Unavailable("network", "no answer")
        store.clock, store.sleep = lambda: now[0], lambda seconds: now.__setitem__(0, now[0] + seconds)
        store.remote.record = silent
        with self.assertRaises(OSError):
            store.read_task(A)
        self.assertLessEqual(now[0], 5.0)

    def test_one_request_without_an_answer_does_not_use_up_a_save(self):
        for op in ("lease", "submit"):
            store, ahead, silent = Host(self.base, op).open(), [0.0], [op]
            store.clock = lambda: time.monotonic() + ahead[0]
            answer = store.remote.call

            def call(function, name, *, deadline=None, **arguments):
                if name in silent:
                    silent.remove(name)
                    ahead[0] += deadline - store.clock()
                    raise model.Unavailable("network", "no answer")
                return answer(function, name, **arguments)
            store.remote.call = call
            with self.subTest(op):
                store.save_task(new_task(A))
                self.assertEqual(silent, [])
                self.assertEqual(store.read_task(A)["id"], A)


class SkillsRecordTest(RemoteCase):
    """The direct write of a skills record: this store has no outbox, so the service answers the command itself."""

    def store(self, **fields):
        """A store whose client config has fields, with task A and its first attempt in the service."""
        config = {**json.loads(self.one.config.read_text()), **fields}
        self.one.config.write_text(json.dumps(config))
        store = self.one.open()
        task = new_task(A, attempts=[{"number": 1, "nonce": "1" * 16, "pane": "w2:p1"}], state="needs-user")
        request = ledger_client.mirror_request(None, model.render_task(task), "attempt")
        store.remote.submit(request["arguments"]["command"])   # an import: a save may not start with an attempt
        return store

    def month(self, store):
        return store.remote.skills_records("2026-12")["records"]

    def test_a_record_is_written_to_the_service_and_a_resend_adds_nothing(self):
        store, record = self.store(skills_records="on"), skills_record(A)
        first, again = store.skills_record(OWNER, record), store.skills_record(OWNER, record)
        self.assertEqual([(answer.existing, answer.applied) for answer in (first, again)],
                         [(False, True), (True, False)])
        self.assertEqual(self.month(store), [record])

    def test_without_the_switch_or_on_a_work_host_nothing_is_sent(self):
        store = self.store()
        wire = Wire(store)
        with self.assertRaises(ValueError):
            store.skills_record(OWNER, skills_record(A))
        store = self.store(skills_records="on")
        work = Wire(store)
        with mock.patch.object(ledger_client, "hostname", return_value=FIXTURE_WORK_HOSTS[0]):
            with self.assertRaises(ValueError):
                store.skills_record(OWNER, skills_record(A))
        self.assertEqual((wire.ops(), work.ops(), self.month(store)), ([], [], []))

    def test_a_lost_answer_is_asked_for_again(self):
        store = self.store(skills_records="on")
        wire = Wire(store, after={"skills_record": lose()})
        store.skills_record(OWNER, skills_record(A))
        self.assertEqual(wire.ops(), ["skills_record"] * 2)
        self.assertEqual(self.month(store), [skills_record(A)])

    def test_one_receive_time_with_two_bodies_is_a_conflict_that_is_not_retried(self):
        store = self.store(skills_records="on")
        store.skills_record(OWNER, skills_record(A))
        wire = Wire(store)
        with self.assertRaises(remote_store.ServiceConflict):
            store.skills_record(OWNER, skills_record(A, gate="waived"))
        self.assertEqual(wire.ops(), ["skills_record"])
        self.assertEqual(self.month(store), [skills_record(A)])

    def test_a_record_with_a_path_is_refused_before_it_is_sent(self):
        store = self.store(skills_records="on")
        wire = Wire(store)
        with self.assertRaises(ValueError):
            store.skills_record(OWNER, skills_record(A, path="/srv/sample"))
        self.assertEqual(wire.ops(), [])


class LeaseTest(RemoteCase):
    def test_the_first_save_claims_a_lease_that_nobody_held(self):
        store = self.one.open()
        wire = Wire(store)
        store.save_task(new_task(A))
        store.save_task(new_task(B))
        claim, = wire.arguments("lease")
        self.assertEqual((claim["controller"], claim["expected_epoch"]), (OWNER, 0))
        self.assertRegex(claim["request_id"], r"^[A-Za-z0-9_-]{8,64}$")
        again = self.one.open()   # the next process holds the same lease
        wire = Wire(again)
        again.save_task(new_task(C))
        self.assertEqual(wire.ops(), ["save"])

    def test_a_claim_whose_answer_was_lost_is_resent_by_the_next_process(self):
        store = self.one.open()
        first = Wire(store, after={"lease": lose(99)})
        with self.assertRaises(OSError):
            store.save_task(new_task(A))
        again = self.one.open()
        second = Wire(again)
        again.save_task(new_task(A))
        self.assertEqual(first.arguments("lease")[0], second.arguments("lease")[0])
        self.assertEqual(second.arguments("save")[0]["command"]["lease_epoch"], 1)

    def test_a_superseded_controller_cannot_save_and_does_not_take_the_lease_back(self):
        self.saved(new_task(A))
        other = self.second_host().open()
        self.assertEqual(other.claim_lease(OWNER, 1), 2)
        store = self.one.open()
        wire = Wire(store)
        task = noted(store.read_task(A), "late")
        before = self.one.exported(A)
        for _ in range(2):
            with self.assertRaises(ValueError) as caught:
                store.save_task(task)
            self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("lease_superseded", 2))
        self.assertEqual(wire.arguments("lease"), [])
        self.assertEqual(self.one.exported(A), before)
        other.save_task(noted(other.read_task(A), "by the new holder"))
        self.assertEqual(store.claim_lease(OWNER, 2), 3)   # only an explicit claim takes it
        store.save_task(noted(store.read_task(A), "back"))

    def leases_on_file(self):
        return {path.name: path.read_bytes() for path in (self.one.state / "leases").glob("*.json")}

    def test_a_refused_claim_leaves_the_lease_on_file(self):
        store = self.saved(new_task(A))
        before = self.leases_on_file()
        self.assertEqual(len(before), 1)
        for expected in (0, 2):
            with self.subTest(expected), self.assertRaises(ValueError) as caught:
                store.claim_lease(OWNER, expected)
            self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("lease_superseded", 1))
            self.assertEqual(self.leases_on_file(), before)
        store.save_task(noted(store.read_task(A), "still the holder"))
        other = self.second_host().open()
        self.assertEqual(other.claim_lease(OWNER, 1), 2)
        late = self.one.open()
        wire = Wire(late)
        with self.assertRaises(ValueError):   # the epoch 2 it asked for in vain is not claimed now
            late.save_task(noted(late.read_task(A), "late"))
        self.assertEqual(wire.arguments("lease"), [])
        other.save_task(noted(other.read_task(A), "by the new holder"))

    def test_a_refused_claim_of_a_lease_never_held_leaves_nothing_on_file(self):
        self.second_host().open().save_task(new_task(A))
        with self.assertRaises(ValueError):
            self.one.open().claim_lease(OWNER, 0)
        self.assertEqual(self.leases_on_file(), {})

    def test_a_claim_lost_on_the_way_and_then_refused_gives_the_held_lease_back(self):
        """The process that sent it is gone; the next one learns that the service refuses it."""
        store = self.saved(new_task(A))
        before = self.leases_on_file()
        Wire(store, before={"lease": lose(99)})
        with self.assertRaises(OSError):
            store.claim_lease(OWNER, 2)
        self.assertNotEqual(self.leases_on_file(), before)
        again = self.one.open()
        again.save_task(noted(again.read_task(A), "still the holder"))
        self.assertEqual(self.leases_on_file(), before)

    def test_a_host_without_a_record_of_the_lease_does_not_take_a_held_one(self):
        self.saved(new_task(A))
        other = self.second_host().open()
        with self.assertRaises(ValueError) as caught:
            other.save_task(noted(other.read_task(A), "stolen"))
        self.assertEqual(caught.exception.reason, "lease_superseded")
        self.assertEqual(notes(self.one.open().read_task(A)), ["Task created"])

    def test_a_lease_taken_for_another_controller_stays_with_its_holder(self):
        """On one host: a takeover by OTHER must fence OWNER's own commands, which share the client state."""
        self.saved(new_task(A))
        taker = self.one.open()
        taker.claim_lease(OWNER, 1, holder=OTHER)
        taker.save_task(noted(taker.read_task(A), "taken over"), holder=OTHER)
        store = self.one.open()
        with self.assertRaises(ValueError) as caught:
            store.save_task(noted(store.read_task(A), "late"))
        self.assertEqual(caught.exception.reason, "lease_superseded")


if __name__ == "__main__":
    unittest.main()
