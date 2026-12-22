"""`tasks.py list --owner` through the owner index: the same answer, from the owner's task files alone.

- For every owner, one without tasks too, with and without --all, the output is, to the byte, what a full parse of the
  task files written here gives; and once the index is whole, a list opens no other owner's task.json and, with remote
  reads, not the read cache either.
- The same after each change made behind save_task's back (a task given to or taken from an owner, by rename and in
  place, a task deleted, a task directory made by another process) and with an index that is torn at any point,
  damaged, of another version, a link or a directory: that read is the full one, and the next uses the index again.
- save_task keeps the index whole: no list after a save, a handoff or a new owner needs a full read.
- What tasks.py refuses in another owner's record it still refuses.
- With remote reads the `changes` request still follows the answer, and not while a breaker or the outbox stops it.
- The conservation check C10, whose lists leave an index in the frozen copy, passes on that copy again and still
  fails for a file that is lost.

Every case runs over the files and over remote reads (the in-process service of test_ledger_reads).
"""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from item_store import SqliteItemStore  # noqa: E402
import ledger_client  # noqa: E402
import ledger_conservation as conservation  # noqa: E402
from ledger_export import export_ledger  # noqa: E402
from ledger_import import import_ledger  # noqa: E402
import tasks  # noqa: E402
import test_ledger_import  # noqa: E402
from test_ledger_reads import Service, private_tmp  # noqa: E402

OWNERS = ["hc:default#t1", "hc:default#t2", "hc:default#t10", "担当 \"3\" \\ x"]
NOBODY = "hc:default#nobody"
INDEX = ".owner-index"
OPENED = None   # the paths opened while it is a list


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def audit(event, args):
    if OPENED is not None and event == "open" and isinstance(args[0], (str, os.PathLike)):
        OPENED.append(os.fspath(args[0]))


sys.addaudithook(audit)


def name_of(number):
    return f"{number:016x}"


class IndexCase(unittest.TestCase):
    reads = "files"

    def setUp(self):
        self.base = private_tmp(self)
        self.root = self.base / "state"
        self.root.mkdir(mode=0o700)
        (self.root / "journal").mkdir()   # an entry that is no task
        for number in range(16):
            self.write(number, OWNERS[number % len(OWNERS)])
        self.service = Service(self.base, self.root, reads=self.reads)
        self.service.sync()
        self.later = []
        for patch in (mock.patch.dict(os.environ, {**self.service.env(), "COS_STATE_DIR": str(self.root)}),
                      mock.patch.dict(ledger_client._SPENT, {"seconds": 0.0}),   # a budget of its own, then the old one
                      mock.patch.object(ledger_client, "detached", lambda *argv: self.later.append(argv))):
            patch.start()
            self.addCleanup(patch.stop)

    def path(self, number):
        return self.root / name_of(number) / "task.json"

    def write(self, number, owner, in_place=False, **fields):
        """A task.json as another process leaves it: renamed over the old one, or written in place."""
        state = ("running", "accepted", "cancelled", "needs-user")[number // 4 % 4]
        history = [{"at": "2026-12-19T00:00:00+00:00", "state": state, "note": f"not {OWNERS[0]}'s", "evidence": []}]
        if number % 5 == 0:
            history.append({**history[0], "linear_waiver": {"reason": "免除"}})
        task = {"id": name_of(number), "owner": owner, "topic": f"課題 {number} of {OWNERS[1]}", "state": state,
                "report_pending": number % 3 == 0, "attempts": [], "history": history, **fields}
        path = self.path(number)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        target = path if in_place else path.with_name("other-process.tmp")
        target.write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not in_place:
            os.replace(target, path)

    def command(self, *argv):
        """(exit code, stdout, stderr, the files opened)."""
        global OPENED
        out, err, OPENED = io.StringIO(), io.StringIO(), []
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = tasks.main(list(argv))
            return code, out.getvalue(), err.getvalue(), OPENED
        finally:
            OPENED = None

    def every_task(self):
        return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(self.root.glob("*/task.json"))]

    def expected(self, owner, everything):
        mine = [task for task in self.every_task() if task["owner"] == owner]
        waivers = [{"task_id": task["id"], "topic": task["topic"], "state": task["state"],
                    "reason": entry["linear_waiver"]["reason"], "at": entry["at"]}
                   for task in mine for entry in task["history"] if "linear_waiver" in entry]
        shown = [task for task in mine if everything or task["state"] not in ("accepted", "cancelled")
                 or task["report_pending"]]
        return json.dumps({"waivers": waivers, "tasks": shown}, ensure_ascii=False) + "\n"

    def assert_lists(self, indexed=True):
        """Every list is the files' answer; indexed: and none read more than the owner's own task files."""
        for owner in [*OWNERS, NOBODY]:
            for extra in ([], ["--all"]):
                with self.subTest(owner=owner, extra=extra):
                    code, out, err, opened = self.command("list", "--owner", owner, *extra)
                    self.assertEqual((code, out, err), (0, self.expected(owner, bool(extra)), ""))
                    if indexed:
                        mine = {str(self.root / task["id"] / "task.json") for task in self.every_task()
                                if task["owner"] == owner}
                        self.assertEqual({path for path in opened if path.endswith("/task.json")}, mine)
                        self.assertEqual([path for path in opened if path.endswith("cache.jsonl")], [])

    def settle(self):
        self.command("list", "--owner", NOBODY)

    def assert_answers_after(self, change):
        """change leaves the first list right, whatever it read, and every later one right and indexed."""
        for owner in [*OWNERS, NOBODY]:
            self.settle()
            change()
            with self.subTest(first=owner):
                code, out, err, _ = self.command("list", "--owner", owner, "--all")
                self.assertEqual((code, out, err), (0, self.expected(owner, True), ""))
        self.assert_lists()


class AnswerTests(IndexCase):
    def test_every_owner_gets_the_files_answer_from_the_owners_files(self):
        self.settle()
        self.assert_lists()

    def test_the_first_list_makes_a_private_index(self):
        self.assert_lists(indexed=False)
        self.assertEqual((self.root / INDEX).stat().st_mode & 0o777, 0o600)
        self.assert_lists()

    def test_a_left_temporary_file_does_not_give_the_index_its_mode(self):
        left = self.root / (INDEX + ".tmp")
        left.write_bytes(b"left by a killed list")
        left.chmod(0o666)
        self.settle()
        self.assertEqual((self.root / INDEX).stat().st_mode & 0o777, 0o600)
        self.assertFalse(left.exists())
        self.assert_lists()

    def test_a_task_given_to_an_owner_by_another_process(self):
        for in_place in (False, True):
            owners = iter(OWNERS * 4)   # another owner each time, the asking one among them
            with self.subTest(in_place=in_place):
                self.assert_answers_after(lambda: self.write(5, next(owners), in_place, topic="given"))

    def test_a_task_taken_from_every_owner_by_another_process(self):
        for number, owner in enumerate(OWNERS):
            self.settle()
            self.write(number, NOBODY)
            code, out, _, _ = self.command("list", "--owner", owner, "--all")
            self.assertEqual((code, out), (0, self.expected(owner, True)))
            self.assertNotIn(name_of(number), out)
        self.assert_lists()

    def test_a_deleted_task(self):
        numbers = iter(range(16))
        self.assert_answers_after(lambda: shutil.rmtree(self.path(next(numbers)).parent))

    def test_a_task_directory_made_by_another_process(self):
        numbers = iter(range(16, 32))

        def make():
            number = next(numbers)
            self.write(number, OWNERS[number % len(OWNERS)])
        self.assert_answers_after(make)

    def test_a_changed_record_of_the_owner(self):
        topics = iter("abcdefgh")
        self.assert_answers_after(lambda: self.write(1, OWNERS[1], topic=next(topics)))


class DamageTests(IndexCase):
    def damaged(self, data):
        (self.root / INDEX).write_bytes(data)
        for owner in (OWNERS[0], OWNERS[3]):
            code, out, err, _ = self.command("list", "--owner", owner, "--all")
            self.assertEqual((code, out, err), (0, self.expected(owner, True), ""))

    def test_an_index_torn_at_any_point(self):
        self.settle()
        whole = (self.root / INDEX).read_bytes()
        for cut in range(0, len(whole), 7):
            with self.subTest(cut=cut):
                self.damaged(whole[:cut])
        self.assert_lists()

    def test_a_save_after_a_torn_index_does_not_join_two_lines(self):
        self.settle()
        whole = (self.root / INDEX).read_bytes()
        for cut in range(len(whole) - 120, len(whole)):
            with self.subTest(cut=cut):
                (self.root / INDEX).write_bytes(whole[:cut])
                tasks.save_task(self.root, {**json.loads(self.path(3).read_text()), "topic": f"cut at {cut}"})
                self.damaged((self.root / INDEX).read_bytes())

    def test_an_index_with_another_owner_in_one_line(self):
        self.settle()
        whole = (self.root / INDEX).read_bytes()
        self.assertIn(b"#t1\"", whole)
        self.damaged(whole.replace(b"#t1\"", b"#t2\""))
        self.assert_lists()

    def test_an_index_of_another_version(self):
        self.settle()
        head, _, rest = (self.root / INDEX).read_bytes().partition(b"\n")
        for other in (b"cos-owner-index 0", b"cos-owner-index 2", b""):
            with self.subTest(head=other):
                self.damaged(other + b"\n" + rest)
                self.assertEqual((self.root / INDEX).read_bytes().partition(b"\n")[0], head)
        self.assert_lists()

    def test_an_index_that_is_a_link_is_not_followed(self):
        self.settle()
        elsewhere = self.base / "elsewhere"
        os.rename(self.root / INDEX, elsewhere)
        os.symlink(elsewhere, self.root / INDEX)
        before = elsewhere.read_bytes()
        tasks.save_task(self.root, {**json.loads(self.path(3).read_text()), "topic": "saved"})
        self.assert_lists(indexed=False)
        self.assert_lists()
        self.assertEqual(elsewhere.read_bytes(), before)

    def test_without_a_place_for_an_index_every_list_still_answers(self):
        (self.root / INDEX).mkdir()
        self.assert_lists(indexed=False)
        self.assertEqual([name for name in os.listdir(self.root) if name.startswith(INDEX)], [INDEX])


class SaveTests(IndexCase):
    def test_a_save_keeps_the_index_whole(self):
        self.settle()
        for number, owner in ((2, OWNERS[2]), (2, OWNERS[0]), (20, OWNERS[3]), (2, NOBODY)):
            tasks.save_task(self.root, {"id": name_of(number), "owner": owner, "topic": "saved", "state": "running",
                                        "report_pending": True, "attempts": [], "history": []})
            self.assert_lists()

    def test_a_handoff_moves_the_task_without_a_full_read(self):
        self.settle()
        code, out, err, _ = self.command("handoff", name_of(0), "--owner", OWNERS[0], "--to", OWNERS[1], "--note", "n")
        self.assertEqual((code, err), (0, ""), out)
        self.assert_lists()
        self.assertIn(name_of(0), self.command("list", "--owner", OWNERS[1])[1])

    def test_many_saves_do_not_grow_the_index_for_ever(self):
        self.settle()
        whole = (self.root / INDEX).stat().st_size
        task = json.loads(self.path(2).read_text())
        for _ in range(700):
            tasks.ledger_store.FileStore(self.root).save_task(task)
        self.assertGreater((self.root / INDEX).stat().st_size, 10 * whole)
        self.settle()
        self.assertLess((self.root / INDEX).stat().st_size, 2 * whole)
        self.assert_lists()


class RefusalTests(IndexCase):
    """A record of another owner that stops the list when every file is read stops it still."""

    def refused(self, number, text):
        self.settle()
        self.path(number).write_text(text)
        for _ in range(2):
            code, out, err, _ = self.command("list", "--owner", OWNERS[0])
            self.assertEqual((code, out), (1, ""))
            self.assertIn("error", json.loads(err))

    def test_a_torn_record(self):
        self.refused(1, self.path(1).read_text()[:-30])

    def test_a_malformed_linear_identifier(self):
        self.refused(1, json.dumps({**json.loads(self.path(1).read_text()),
                                    "linear": {"child": "not an identifier", "parent": "ABC-1"}}))

    def test_a_malformed_linear_identifier_that_save_task_wrote(self):
        self.settle()
        tasks.save_task(self.root, {**json.loads(self.path(1).read_text()),
                                    "linear": {"child": "not an identifier", "parent": "ABC-1"}})
        code, out, err, _ = self.command("list", "--owner", OWNERS[0])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Linear identifier", json.loads(err)["error"])

    def test_a_record_without_an_owner(self):
        task = json.loads(self.path(1).read_text())
        del task["owner"]
        self.refused(1, json.dumps(task))


class ReaderTests(IndexCase):
    def test_read_only_commands_leave_the_index_alone(self):
        self.settle()
        before = (self.root / INDEX).read_bytes()
        self.write(1, OWNERS[0])
        self.command("prs", "--owner", OWNERS[0])
        self.command("linear-audit", "--owner", OWNERS[0])
        self.assertEqual((self.root / INDEX).read_bytes(), before)


def over_remote_reads(case):
    return type("Remote" + case.__name__, (case,), {"reads": "remote", "__module__": __name__})


RemoteAnswerTests = over_remote_reads(AnswerTests)
RemoteDamageTests = over_remote_reads(DamageTests)
RemoteSaveTests = over_remote_reads(SaveTests)
RemoteRefusalTests = over_remote_reads(RefusalTests)


class FeedTests(IndexCase):
    """The `changes` request of a read that the index answered."""

    reads = "remote"

    def setUp(self):
        super().setUp()
        self.settle()
        self.later.clear()

    def record(self):
        return self.service.reads("list")

    def test_the_request_follows_the_answer_in_a_process_of_its_own(self):
        self.command("list", "--owner", OWNERS[0])
        self.assertEqual(self.later, [("reads", "feed", "--root", str(self.root))])
        read = self.record()
        self.assertEqual((read["source"], read["reason"], read["calls"], read["count"], read["feed"]),
                         ("files", "index", 0, 4, "later"))

    def test_a_change_behind_the_index_is_asked_for_before_the_answer(self):
        self.write(1, OWNERS[1], topic="edited")
        self.command("list", "--owner", OWNERS[0])
        self.assertGreater(self.record()["calls"], 0)
        self.assertEqual(self.later, [])

    def test_no_request_follows_while_the_service_is_behind_or_silent(self):
        state = self.service.client_state
        ledger_client.Breaker(state / ledger_client.READ_BREAKER).trip("network")
        self.command("list", "--owner", OWNERS[0])
        ledger_client.Breaker(state / ledger_client.READ_BREAKER).reset()
        ledger_client.Outbox(state / "outbox").put({"request_id": "r", "v": 1})
        self.assert_lists()
        self.assertEqual(self.later, [])
        self.assertNotIn("feed", self.record())

    def test_a_config_that_cannot_run_remote_reads_is_still_refused(self):
        self.service.write_config(backend="files")
        code, out, err, _ = self.command("list", "--owner", OWNERS[0])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("needs backend", json.loads(err)["error"])


class ProcessTests(unittest.TestCase):
    def test_a_case_leaves_the_mirror_its_network_time(self):
        """The mirror sends for PROCESS_BUDGET seconds per process: saves here must not use up another module's."""
        result = unittest.TestResult()
        with mock.patch.dict(ledger_client._SPENT, {"seconds": 0.0}):   # none left would hide a save that spends some
            SaveTests("test_a_save_keeps_the_index_whole").run(result)
            self.assertEqual(ledger_client._SPENT, {"seconds": 0.0})
        self.assertTrue(result.testsRun == 1 and result.wasSuccessful(), result.failures + result.errors)


class ConservationTests(unittest.TestCase):
    """ledger_conservation.py's C10: its lists write the index into the frozen copy, unless that is read-only."""

    def setUp(self):
        self.base = private_tmp(self)
        patch = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.base / "no-config.json")})
        patch.start()
        self.addCleanup(patch.stop)
        self.frozen = self.base / "frozen"
        self.frozen.mkdir(mode=0o700)
        test_ledger_import.build_ledger(self.frozen)
        self.store = SqliteItemStore(self.base / "ledger.sqlite3")
        self.addCleanup(self.store.close)
        self.blobs = self.base / "blobs"
        import_ledger(self.frozen, self.store, self.blobs)

    def failures(self, name, change=lambda exported: None):
        exported = self.base / name
        export_ledger(self.store, exported, self.blobs)
        change(exported)
        return conservation.c10_round_trip(self.frozen, exported, conservation.frozen_tasks(self.frozen))["failures"]

    def test_c10_passes_again_on_a_copy_that_holds_the_index(self):
        self.assertEqual(self.failures("first"), [])
        self.assertTrue((self.frozen / INDEX).is_file())
        self.assertEqual(self.failures("second"), [])
        (self.frozen / (INDEX + ".tmp")).write_bytes(b"left by a killed list")
        self.assertEqual(self.failures("third"), [])

    def test_c10_still_fails_for_the_one_file_that_is_lost(self):
        self.failures("first")
        lost = f"{test_ledger_import.T1}/inbox/1-100-aa.json"
        self.assertEqual(self.failures("second", lambda exported: (exported / lost).unlink()),
                         [{"file": lost, "frozen": True, "exported": False}])

    def test_only_the_index_of_the_root_is_passed_over(self):
        stray = f"{test_ledger_import.T1}/{INDEX}"
        (self.frozen / stray).write_bytes(b"x")
        self.assertIn({"file": stray, "frozen": True, "exported": False}, self.failures("first"))


if __name__ == "__main__":
    unittest.main()
