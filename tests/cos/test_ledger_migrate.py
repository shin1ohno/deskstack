"""The switch from ledger.jsonl to the unified ledger loses no change (contracts/board.md, "Item records").

Every value is Sample Co. data.
"""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import ids, ledger, store
from deskstack.commands import ledger as ledger_cmd

import ledger_import  # the kernel (skills/chief-of-staff/scripts), on sys.path via deskstack.ledger  # noqa: E402
import ledger_store  # noqa: E402


class SwitchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        env = mock.patch.dict(os.environ, {
            "DESKSTACK_HOME": str(self.home), "DESKSTACK_SEED": "1",
            "COS_LEDGER_CONFIG": str(self.base / "no-client-config.json")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DESKSTACK_RUN", None)
        self.at("10:00")
        ids.reset()
        self.addCleanup(ids.reset)
        self.root = self.new_root("unified")

    def at(self, clock):
        os.environ["DESKSTACK_NOW"] = f"2027-01-12T{clock}:00+09:00"

    def new_root(self, name):
        root = self.base / name
        root.mkdir(mode=0o700)
        return root

    def import_by_hand(self, root=None):
        ledger_import.import_secretary(store.path("ledger"),
                                       ledger_import.open_item_target(f"files:{root or self.root}"))

    def configure(self, root):
        """config.json names root, or no ledger at all when root is None."""
        config = {"connector": "fake", **({"ledger": {"root": str(root)}} if root else {})}
        (self.home / "config.json").write_text(json.dumps(config), encoding="utf-8")

    def unified(self, root=None):
        return ledger_store.open_items(root or self.root).items()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger_cmd.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def assert_refused_naming(self, item_id, *argv):
        code, out, err = self.cli(*argv)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(item_id, err)


class ReadDuringAnAppendTest(SwitchCase):
    """A reader may see a line of another command half written: a filesystem need not show an append in one step."""

    def list_during(self, write):
        """The items listed by a reader that started while the line of write() was half in its file."""
        real_write, results, failures = os.write, [], []

        def read():
            try:
                results.extend(ledger.list_items())
            except Exception as error:   # noqa: BLE001 - reported by the test
                failures.append(error)

        reader = threading.Thread(target=read)

        def in_two_steps(descriptor, data):
            if reader.ident is not None or not data.endswith(b"}\n"):
                return real_write(descriptor, data)
            half = real_write(descriptor, data[:len(data) // 2])
            reader.start()
            reader.join(timeout=0.5)   # a reader that waits for this writer is still there afterwards
            return half + real_write(descriptor, data[half:])

        with mock.patch.object(os, "write", in_two_steps):
            write()
        reader.join(timeout=30)
        self.assertEqual(failures, [])
        return results

    def test_a_list_during_an_append_shows_the_whole_change(self):
        for place, root in (("ledger.jsonl", None), ("the unified ledger", self.root)):
            with self.subTest(place):
                self.configure(root)
                item_id = ledger.open_item("tracking", "Sample Co. parcel")
                listed = self.list_during(lambda: ledger.update(item_id, state="doing"))
                self.assertEqual({i["item_id"]: i["state"] for i in listed}[item_id], "doing")
                ledger.close(item_id, "completed")
                if root is None:   # the next place starts without items of this one
                    os.rename(store.path("ledger"), self.home / "done.jsonl")

    def test_a_line_that_nobody_finishes_is_refused_at_once(self):
        item_id = ledger.open_item("tracking", "Sample Co. parcel")
        ledger.migrate(str(self.root))
        with (self.root / "items" / "events.jsonl").open("ab") as log:
            log.write(b'{"at":"2027-01-12T10:')
        with mock.patch.object(ledger_store, "LOCK_SECONDS", 1):   # a command that waits for its own lock gives up
            for argv in (("list",), ("close", item_id, "--reason", "completed"), ("migrate",)):
                with self.subTest(argv[0]):
                    code, out, err = self.cli(*argv)
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("torn line", err)


class ChangeAfterTheImportTest(SwitchCase):
    """The import and the config change made by hand, with a write to ledger.jsonl between the two."""

    def switch_with(self, change):
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        self.import_by_hand()
        self.at("10:10")
        change(item_id)
        self.configure(self.root)
        return item_id

    def test_an_update_between_import_and_switch_is_not_hidden(self):
        item_id = self.switch_with(lambda i: ledger.update(i, due="2027-01-15T18:00:00+09:00"))
        for argv in (("list",), ("show", item_id), ("close", item_id, "--reason", "completed")):
            with self.subTest(argv=argv):
                self.assert_refused_naming(item_id, *argv)

    def test_a_close_between_import_and_switch_is_not_hidden(self):
        item_id = self.switch_with(lambda i: ledger.close(i, "completed"))
        for argv in (("list",), ("show", item_id), ("update", item_id, "--json", '{"state": "doing"}')):
            with self.subTest(argv=argv):
                self.assert_refused_naming(item_id, *argv)

    def test_two_different_items_under_one_id_are_not_read_as_one(self):
        for age, unified_at in (("older", "2027-01-12T10:30:00+09:00"), ("newer", "2027-01-12T09:30:00+09:00")):
            with self.subTest(ledger_jsonl=age), tempfile.TemporaryDirectory(dir=self.base) as home, \
                    mock.patch.dict(os.environ, {"DESKSTACK_HOME": home}), mock.patch.object(self, "home", Path(home)):
                root = self.new_root(age)
                item_id = ledger.open_item("commitment", "Sample Co. invoice")
                ledger_store.open_items(root).open("tracking", "Sample Co. visit", item_id=item_id, at=unified_at)
                self.configure(root)
                for argv in (("list",), ("show", item_id), ("close", item_id, "--reason", "completed")):
                    with self.subTest(argv=argv):
                        self.assert_refused_naming(item_id, *argv)

    def test_a_switch_without_a_change_between_reads_and_writes_on(self):
        item_id = self.switch_with(lambda i: None)
        self.assertEqual(self.cli("list")[0], 0)
        ledger.close(item_id, "completed")
        self.assertTrue(ledger.fold()[item_id]["closed"])


class LostRootTest(SwitchCase):
    """config.json stops naming the root that holds the items."""

    def closed_after_a_switch_by_hand(self):
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        self.import_by_hand()
        self.configure(self.root)
        ledger.close(item_id, "completed")
        return item_id

    def assert_ledger_refuses(self):
        with self.assertRaises(ledger.LedgerError):
            ledger.fold()
        with self.assertRaises(ledger.LedgerError):
            ledger.open_item("commitment", "Sample Co. order")

    def test_an_unset_root_does_not_reopen_an_imported_item(self):
        item_id = self.closed_after_a_switch_by_hand()
        rows = store.read_all("ledger")
        self.configure(None)
        self.assert_ledger_refuses()
        self.assertEqual(store.read_all("ledger"), rows)
        self.configure(self.root)
        self.assertTrue(ledger.fold()[item_id]["closed"])

    def test_an_empty_directory_as_root_does_not_reopen_an_imported_item(self):
        item_id = self.closed_after_a_switch_by_hand()
        empty = self.new_root("not-mounted")
        self.configure(empty)
        self.assert_ledger_refuses()
        self.assertEqual(list(empty.iterdir()), [])
        self.configure(self.root)
        self.assertTrue(ledger.fold()[item_id]["closed"])

    def test_a_close_that_stopped_halfway_does_not_leave_the_item_open_without_the_root(self):
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        self.import_by_hand()
        self.configure(self.root)
        with mock.patch.object(os, "replace", side_effect=KeyboardInterrupt), contextlib.suppress(KeyboardInterrupt):
            ledger.close(item_id, "completed")
        self.configure(None)
        self.assertEqual(ledger.fold(), self.unified())   # the close did not happen on either side

    def test_a_lost_root_is_an_error_when_every_item_was_opened_in_the_unified_ledger(self):
        self.configure(self.root)
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        for wrong in (None, self.new_root("not-mounted")):
            with self.subTest(root=wrong and wrong.name):
                self.configure(wrong)
                self.assert_ledger_refuses()
        self.configure(self.root)
        self.assertEqual(list(ledger.fold()), [item_id])

    def test_a_lost_root_is_an_error_for_an_item_opened_there_before_the_import(self):
        waiting = ledger.open_item("commitment", "Sample Co. invoice")   # in ledger.jsonl, never imported
        self.configure(self.root)
        opened = ledger.open_item("tracking", "Sample Co. parcel")
        rows = store.read_all("ledger")
        for wrong in (None, self.new_root("not-mounted")):
            self.configure(wrong)
            for argv in (("list",), ("show", waiting), ("open", "--kind", "tracking", "--title", "Sample Co. order"),
                         ("update", waiting, "--json", '{"state": "doing"}')):
                with self.subTest(root=wrong and wrong.name, argv=argv[0]):
                    self.assert_refused_naming(opened, *argv)
        self.assertEqual(store.read_all("ledger"), rows)
        self.configure(None)
        self.assert_refused_naming(opened, "migrate", "--root", str(self.new_root("other")))
        self.configure(self.root)
        self.assertEqual(set(ledger.fold()), {waiting, opened})
        ledger.migrate()
        self.assertEqual(set(self.unified()), {waiting, opened})

    def test_after_migrate_a_lost_root_is_an_error_and_the_right_one_works_again(self):
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        ledger.migrate(str(self.root))
        ledger.close(item_id, "completed")
        for wrong in (None, self.new_root("not-mounted")):
            with self.subTest(root=wrong and wrong.name):
                self.configure(wrong)
                self.assert_ledger_refuses()
                self.assertFalse(store.path("ledger").exists())
        self.configure(self.root)
        self.assertTrue(ledger.fold()[item_id]["closed"])

    def test_migrate_refuses_a_root_that_lacks_the_items_and_accepts_the_one_that_holds_them(self):
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        ledger.migrate(str(self.root))
        self.configure(None)
        with self.assertRaises(ledger.LedgerError):
            ledger.migrate(str(self.new_root("other")))
        ledger.migrate(str(self.root))
        self.assertEqual(list(ledger.fold()), [item_id])


class SwitchedByOldCodeTest(SwitchCase):
    """A switch made before ledger-root.json existed: imported, configured and written to, and no binding file."""

    def setUp(self):
        super().setUp()
        self.done = ledger.open_item("commitment", "Sample Co. invoice")
        self.other = ledger.open_item("tracking", "Sample Co. parcel")
        self.import_by_hand()
        self.configure(self.root)
        # The old code wrote through the kernel and left no other trace in the state directory.
        ledger_store.open_items(self.root).close(self.done, "completed", at="2027-01-12T10:20:00+09:00")
        self.assertEqual(sorted(path.name for path in self.home.iterdir()),
                         ["config.json", "ledger.jsonl", "ledger.lock"])

    def assert_every_command_refuses(self):
        rows = store.read_all("ledger")
        for argv in (("list",), ("show", self.done), ("open", "--kind", "tracking", "--title", "Sample Co. order"),
                     ("update", self.done, "--json", '{"state": "doing"}'),
                     ("close", self.done, "--reason", "completed")):
            with self.subTest(refused=argv[0]):
                code, out, err = self.cli(*argv)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(str(self.root), err)   # where the items are, and how to start without them
                self.assertIn(str(self.home / "ledger-root.json"), err)
        self.assertEqual(store.read_all("ledger"), rows)

    def test_a_root_lost_after_any_command_does_not_reopen_a_closed_item(self):
        state = {path.name: path.read_bytes() for path in self.home.iterdir()}
        first_commands = (("list",), ("show", self.done), ("open", "--kind", "tracking", "--title", "Sample Co. order"),
                          ("update", self.other, "--json", '{"state": "doing"}'))
        for number, argv in enumerate(first_commands):
            with self.subTest(first=argv[0]), tempfile.TemporaryDirectory(dir=self.base) as home, \
                    mock.patch.dict(os.environ, {"DESKSTACK_HOME": home}), mock.patch.object(self, "home", Path(home)):
                for name, content in state.items():
                    (self.home / name).write_bytes(content)
                code, _, err = self.cli(*argv)
                self.assertEqual(code, 0, err)
                for wrong in (None, self.new_root(f"not-mounted-{number}")):
                    self.configure(wrong)
                    self.assert_every_command_refuses()
                self.configure(self.root)
                self.assertTrue(ledger.fold()[self.done]["closed"])

    def test_a_refused_migrate_also_remembers_the_root(self):
        store.append("ledger", {"v": 2, "record": "item", "at": "2027-01-12T10:30:00+09:00", "op": "update",
                                "item_id": self.done, "seq": 2, "state": "doing"})
        self.assert_refused_naming(self.done, "migrate")
        self.configure(None)
        self.assert_every_command_refuses()

    def test_a_root_that_cannot_be_remembered_is_an_error(self):
        with mock.patch.object(os, "replace", side_effect=OSError(28, "No space left on device")):
            code, out, err = self.cli("list")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(str(self.home / "ledger-root.json"), err)
        self.assertEqual(self.cli("list")[0], 0)

    def test_a_wrong_root_is_not_remembered_and_the_right_one_works_again(self):
        self.configure(self.new_root("not-mounted"))
        self.assertEqual(self.cli("list")[0], 0)
        opened = ledger.open_item("tracking", "Sample Co. order")
        ledger.update(opened, state="doing")
        self.configure(self.root)
        self.assertTrue(ledger.fold()[self.done]["closed"])

    def test_another_item_under_the_same_id_does_not_make_a_root_the_right_one(self):
        foreign = self.new_root("foreign")
        ledger_store.open_items(foreign).open("tracking", "Sample Co. visit", item_id=self.done,
                                              at="2027-01-12T10:30:00+09:00")
        self.configure(foreign)
        self.assert_refused_naming(self.done, "list")
        self.configure(self.root)
        self.assertTrue(ledger.fold()[self.done]["closed"])
        self.configure(None)
        self.assert_every_command_refuses()   # and names the right root


class MigrateTest(SwitchCase):
    """`deskstack ledger migrate`: import, archive and config change in one command."""

    def sqlite_root(self):
        root = self.new_root("sqlite-root")
        database = self.new_root("db") / "ledger.sqlite3"
        ledger_import.open_item_target(f"sqlite:{database}")
        (root / "config.json").write_text(json.dumps({"boundary": "work", "backend": "sqlite",
                                                      "path": str(database)}), encoding="utf-8")
        return root

    def test_the_items_read_the_same_after_the_move_and_new_ones_open_in_the_unified_ledger(self):
        for root in (self.root, self.sqlite_root()):
            with self.subTest(root=root.name), tempfile.TemporaryDirectory(dir=self.base) as home, \
                    mock.patch.dict(os.environ, {"DESKSTACK_HOME": home}):
                config = Path(home) / "config.json"
                config.write_text('{"connector": "fake"}', encoding="utf-8")
                done = ledger.open_item("commitment", "Sample Co. invoice")
                waiting = ledger.open_item("awaiting_reply", "Sample Co. answer", counterpart="p-sample-buyer")
                ledger.close(done, "completed")
                ledger.mark_seen(done)
                before, raw = ledger.fold(), store.path("ledger").read_bytes()
                code, out, err = self.cli("migrate", "--root", str(root))
                self.assertEqual(code, 0, err)
                receipt = json.loads(out)
                self.assertEqual((receipt["items"], receipt["events"]), (2, 4))
                self.assertEqual(json.loads(config.read_text(encoding="utf-8")),
                                 {"connector": "fake", "ledger": {"root": str(root)}})
                self.assertEqual(ledger.fold(), before)
                self.assertFalse(store.path("ledger").exists())
                self.assertEqual(Path(receipt["archive"]).read_bytes(), raw)
                ledger.update(waiting, state="doing")
                new = ledger.open_item("commitment", "Sample Co. order")
                self.assertEqual(set(self.unified(root)), {done, waiting, new})
                self.assertEqual(self.unified(root)[waiting]["state"], "doing")
                self.assertFalse(store.path("ledger").exists())

    def test_a_change_after_an_import_by_hand_moves_along(self):
        for name, change in (("update", lambda i: ledger.update(i, due="2027-01-15T18:00:00+09:00")),
                             ("close", lambda i: ledger.close(i, "completed"))):
            with self.subTest(change=name), tempfile.TemporaryDirectory(dir=self.base) as home, \
                    mock.patch.dict(os.environ, {"DESKSTACK_HOME": home}):
                root = self.new_root(f"root-{name}")
                item_id = ledger.open_item("commitment", "Sample Co. invoice")
                self.import_by_hand(root)
                change(item_id)
                late = ledger.open_item("tracking", "Sample Co. parcel")
                want = ledger.fold()
                (Path(home) / "config.json").write_text(json.dumps({"ledger": {"root": str(root)}}), encoding="utf-8")
                self.assertEqual(self.cli("migrate")[0], 0)
                self.assertEqual(ledger.fold(), want)
                self.assertEqual(set(self.unified(root)), {item_id, late})

    def test_a_second_run_changes_nothing(self):
        ledger.open_item("commitment", "Sample Co. invoice")
        ledger.migrate(str(self.root))
        files = {path: path.read_bytes() for path in self.base.rglob("*") if path.is_file()}
        receipt = ledger.migrate(str(self.root))
        self.assertEqual((receipt["events"], receipt["archive"]), (0, None))
        self.assertEqual({path: path.read_bytes() for path in self.base.rglob("*") if path.is_file()}, files)

    def test_a_run_that_stopped_anywhere_is_finished_by_the_next_one(self):
        # Every step that changes a file ends in one of these calls; stopping before each one covers every state
        # that a killed run can leave behind.
        class Killed(BaseException):
            pass

        def stop_at(count):
            """os.write of an item event, os.replace and os.rename, of which call number `count` never happens."""
            calls = []

            def guarded(real):
                def call(*args, **kwargs):
                    calls.append(real)
                    if len(calls) == count:
                        raise Killed
                    return real(*args, **kwargs)
                return call
            return [mock.patch.object(os, name, guarded(getattr(os, name))) for name in ("write", "replace", "rename")]

        for count in range(1, 20):
            with self.subTest(stopped_at=count), tempfile.TemporaryDirectory(dir=self.base) as home, \
                    mock.patch.dict(os.environ, {"DESKSTACK_HOME": home}):
                root = self.new_root(f"root-{count}")
                item_id = ledger.open_item("commitment", "Sample Co. invoice")
                ledger.update(item_id, state="doing")
                ledger.open_item("tracking", "Sample Co. parcel")
                want = ledger.fold()
                with contextlib.ExitStack() as stack:
                    for patch in stop_at(count):
                        stack.enter_context(patch)
                    try:
                        ledger.migrate(str(root))
                        break
                    except Killed:
                        pass
                self.assertEqual(ledger.fold(), want)   # nothing is lost or doubled in between
                ledger.close(item_id, "completed")      # and the ledger takes writes
                want = ledger.fold()
                ledger.migrate(str(root))
                self.assertEqual(ledger.fold(), want)
                self.assertEqual(self.unified(root), want)
        self.assertGreater(count, 5)   # three events, two JSON files and the rename were each stopped once

    def test_a_write_that_waited_for_the_move_lands_in_the_unified_ledger(self):
        # The writer has chosen ledger.jsonl and is about to take its lock when the whole move happens.
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        real_lock, moved = store.lock, []

        def lock(name):
            if not moved:
                moved.append(True)
                ledger.migrate(str(self.root))
            return real_lock(name)

        with mock.patch.object(store, "lock", lock):
            ledger.close(item_id, "completed")
        self.assertTrue(moved)
        self.assertTrue(self.unified()[item_id]["closed"])
        self.assertFalse(store.path("ledger").exists())

    def test_an_open_that_waited_for_the_move_lands_in_the_unified_ledger(self):
        real_lock, moved = store.lock, []

        def lock(name):
            if not moved:
                moved.append(True)
                ledger.migrate(str(self.root))
            return real_lock(name)

        with mock.patch.object(store, "lock", lock):
            item_id = ledger.open_item("tracking", "Sample Co. parcel")
        self.assertTrue(moved)
        self.assertEqual(list(self.unified()), [item_id])
        self.assertFalse(store.path("ledger").exists())

    def test_no_acknowledged_write_is_lost_while_writers_run_through_the_move(self):
        items = [ledger.open_item("tracking", f"Sample Co. parcel {n}") for n in range(3)]
        acknowledged, failures, started = {}, [], threading.Barrier(len(items) + 1)

        def writer(item_id):
            try:
                for n in range(12):
                    ledger.update(item_id, links=[f"n:{n}"])
                    acknowledged[item_id] = [f"n:{n}"]
                    if n == 2:
                        started.wait(timeout=30)
            except Exception as error:   # noqa: BLE001 - reported by the test
                failures.append(error)

        threads = [threading.Thread(target=writer, args=(item_id,)) for item_id in items]
        for thread in threads:
            thread.start()
        started.wait(timeout=30)
        ledger.migrate(str(self.root))
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(failures, [])
        self.assertEqual({i: item["links"] for i, item in self.unified().items()}, acknowledged)
        events = ledger_store.open_items(self.root).events()
        self.assertEqual([sum(e["item_id"] == i for e in events) for i in items], [13, 13, 13])
        self.assertFalse(store.path("ledger").exists())

    def changed_on_both_sides(self):
        """An item closed in ledger.jsonl after the import and updated in the unified ledger."""
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        self.import_by_hand()
        ledger.close(item_id, "completed")
        ledger_store.open_items(self.root).update(item_id, at="2027-01-12T10:20:00+09:00", state="doing")
        self.configure(self.root)
        return item_id

    def test_an_item_changed_on_both_sides_stops_the_move_before_any_write(self):
        item_id = self.changed_on_both_sides()
        other = ledger_store.open_items(self.root)
        rows, events = store.read_all("ledger"), other.events()
        self.assert_refused_naming(item_id, "list")
        self.assert_refused_naming(item_id, "migrate")
        self.assertEqual((store.read_all("ledger"), other.events()), (rows, events))

    def test_keep_unified_settles_the_conflict_and_leaves_the_rows_in_the_archive(self):
        item_id = self.changed_on_both_sides()
        rows = store.path("ledger").read_bytes()
        code, out, err = self.cli("migrate", "--keep-unified", item_id)
        self.assertEqual(code, 0, err)
        receipt = json.loads(out)
        self.assertEqual(receipt["kept_unified"], [item_id])
        self.assertEqual(Path(receipt["archive"]).read_bytes(), rows)
        self.assertEqual((ledger.fold()[item_id]["state"], ledger.fold()[item_id]["closed"]), ("doing", False))

    def test_two_different_items_under_one_id_stop_the_move_before_any_write(self):
        for name, unified_at in (("ledger.jsonl is older", "2027-01-12T10:30:00+09:00"),
                                 ("ledger.jsonl is newer", "2027-01-12T09:30:00+09:00")):
            with self.subTest(name), tempfile.TemporaryDirectory(dir=self.base) as home, \
                    mock.patch.dict(os.environ, {"DESKSTACK_HOME": home}):
                root = self.new_root(name.replace(" ", "-"))
                item_id = ledger.open_item("commitment", "Sample Co. invoice")
                unified = ledger_store.open_items(root)
                unified.open("tracking", "Sample Co. visit", item_id=item_id, at=unified_at)
                rows, events = store.path("ledger").read_bytes(), unified.events()
                self.assert_refused_naming(item_id, "migrate", "--root", str(root))
                self.assertEqual((store.path("ledger").read_bytes(), unified.events()), (rows, events))
                self.assertFalse((Path(home) / "config.json").exists())
                code, out, err = self.cli("migrate", "--root", str(root), "--keep-unified", item_id)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["kept_unified"], [item_id])
                self.assertEqual(ledger.fold()[item_id]["title"], "Sample Co. visit")

    def test_a_read_that_meets_the_rename_shows_the_moved_items(self):
        # The whole move happens when the reader is about to open ledger.jsonl.
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        real_open, moved = Path.open, []

        def open_after_the_move(path, *args, **kwargs):
            if path.name == "ledger.jsonl" and not moved:
                moved.append(True)
                ledger.migrate(str(self.root))
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", open_after_the_move):
            code, out, err = self.cli("list")
        self.assertTrue(moved)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([item["item_id"] for item in json.loads(out)], [item_id])

    def test_a_later_ledger_jsonl_gets_an_archive_of_its_own(self):
        ledger.open_item("commitment", "Sample Co. invoice")
        first = Path(ledger.migrate(str(self.root))["archive"])
        kept = first.read_bytes()
        store.append("ledger", {"v": 1, "at": "2027-01-12T10:30:00+09:00", "op": "open", "kind": "tracking",
                                "item_id": "it-20270112-00a1", "title": "Sample Co. parcel", "state": "waiting"})
        second = Path(ledger.migrate()["archive"])
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), kept)
        self.assertIn("it-20270112-00a1", self.unified())

    def test_a_refused_move_changes_nothing(self):
        item_id = ledger.open_item("commitment", "Sample Co. invoice")
        cases = {"no root": (), "relative": ("--root", "unified"), "absent": ("--root", str(self.base / "absent"))}
        for case, argv in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.cli("migrate", *argv)[0], 1)
                self.assertFalse((self.home / "config.json").exists())
                self.assertEqual(list(ledger.fold()), [item_id])
        self.assertFalse((self.base / "absent").exists())
        self.configure(self.new_root("current"))
        with self.subTest(case="config.json names another root"):
            self.assertEqual(self.cli("migrate", "--root", str(self.root))[0], 1)
            self.assertEqual(self.unified(), {})

    def test_a_row_the_import_cannot_read_stops_the_move(self):
        ledger.open_item("commitment", "Sample Co. invoice")
        with store.path("ledger").open("a", encoding="utf-8") as handle:
            handle.write('{"v": 2, "record": "item"')
        self.assertEqual(self.cli("migrate", "--root", str(self.root))[0], 1)
        self.assertEqual(self.unified(), {})
        self.assertFalse((self.home / "config.json").exists())

    def test_a_run_that_lost_its_turn_moves_nothing(self):  # GT27
        ledger.open_item("commitment", "Sample Co. invoice")
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": "7"}):
            self.assertEqual(self.cli("migrate", "--root", str(self.root))[0], 3)
        self.assertEqual(self.unified(), {})
        self.assertTrue(store.path("ledger").exists())


if __name__ == "__main__":
    unittest.main()
