"""GT14: deskstack writes only item records and reads task records only through the dump."""

import builtins
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.a import HomeTestCase
from deskstack import board, cos_reader, ledger

DUMP = json.loads((Path(__file__).parent / "data" / "cos-dump-small.json").read_text(encoding="utf-8"))


def tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(oct(path.stat().st_mode).encode())
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


@unittest.skipUnless(shutil.which("ruby"), "ruby is needed to run a board.rb stand-in")
class CosReadOnlyTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state = base / "cos-state"
        task = self.state / "tasks" / f"{0xb1:016x}"
        task.mkdir(parents=True)
        (task / "task.json").write_text(json.dumps({"id": f"{0xb1:016x}", "state": "running"}))
        (task / "checklist-1.json").write_text(json.dumps({"items": []}))
        dump = dict(DUMP, state_dir=str(self.state))
        (self.state / "dump.json").write_text(json.dumps(dump, ensure_ascii=False))
        self.board_rb = base / "board.rb"
        self.board_rb.write_text(
            'abort "usage" unless ARGV == ["--dump-json", "--no-gh"]\n'
            f'print File.read({json.dumps(str(self.state / "dump.json"))})\n')
        for path in sorted(self.state.rglob("*"), reverse=True):
            path.chmod(0o555 if path.is_dir() else 0o444)
        self.state.chmod(0o555)

    def tearDown(self):
        for path in [self.state, *self.state.rglob("*")]:
            path.chmod(stat.S_IRWXU)
        self.tmp.cleanup()
        super().tearDown()

    def test_board_reads_only_through_the_dump_command(self):  # GT14
        before = tree_hash(self.state)
        calls = []
        real_run, real_open = subprocess.run, builtins.open

        def watched_run(argv, *args, **kwargs):
            calls.append(list(argv))
            return real_run(argv, *args, **kwargs)

        def watched_open(file, *args, **kwargs):
            if not isinstance(file, int) and str(Path(file).resolve()).startswith(str(self.state.resolve())):
                raise AssertionError(f"opened a CoS state file directly: {file}")
            return real_open(file, *args, **kwargs)

        with mock.patch.object(subprocess, "run", watched_run), \
                mock.patch.object(builtins, "open", watched_open), \
                mock.patch.object(io, "open", watched_open):
            read = cos_reader.read({"cos": {"board_rb": str(self.board_rb)}})
            built = board.build(read)
        self.assertEqual(read.mode, "dump_command", read.error)
        self.assertEqual(calls, [["ruby", str(self.board_rb), "--dump-json", "--no-gh"]])
        self.assertEqual(len(built["columns"]["working"]), 2)
        self.assertEqual(tree_hash(self.state), before)

    def test_both_doors_set_is_an_error_not_a_guess(self):
        read = cos_reader.read({"cos": {"board_rb": str(self.board_rb), "dump_file": "x.json"}})
        self.assertEqual(read.mode, "error")
        self.assertIsNone(read.dump)

    def test_failing_board_is_reported_as_error(self):
        self.board_rb.write_text('exit 4\n')
        read = cos_reader.read({"cos": {"board_rb": str(self.board_rb)}})
        self.assertEqual(read.mode, "error")
        built = board.build(read, items={})
        self.assertEqual(built["sources"]["cos"]["mode"], "error")
        self.assertEqual(built["errors"][0]["source"], "cos")

    def test_no_cos_config_is_absent(self):
        self.assertEqual(cos_reader.read({}).mode, "absent")


class DumpItemSectionTest(HomeTestCase):
    def test_the_dumps_item_section_is_dropped(self):  # GT14: items are read directly, never twice
        dump_file = Path(self.home) / "dump.json"
        section = {"label": "secretary", "counts": {"open": 1, "needs": 0, "done": 0},
                   "rows": [{"id": "it-20270112-0001", "title": "board.rb の写し"}]}
        dump_file.write_text(json.dumps(dict(DUMP, secretary=section), ensure_ascii=False), encoding="utf-8")
        read = cos_reader.read({"cos": {"dump_file": str(dump_file)}})
        self.assertEqual(read.mode, "dump_file", read.error)
        self.assertNotIn("secretary", read.dump)
        merged = board.render_agent_board(board.build(read, items={}), read)
        self.assertNotIn("board.rb の写し", json.dumps(merged, ensure_ascii=False))


class UnifiedRootTest(HomeTestCase):
    """GT14 with config.json ledger.root: deskstack writes item records and leaves task records alone."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "cos-state"
        task = self.root / "tasks" / f"{0xb1:016x}"
        task.mkdir(parents=True)
        (task / "task.json").write_text(json.dumps({"id": f"{0xb1:016x}", "state": "running"}))
        for path in [*sorted(task.parent.rglob("*"), reverse=True), task.parent]:
            path.chmod(0o555 if path.is_dir() else 0o444)
        self.root.chmod(0o700)
        self._client_env = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(Path(self.tmp.name) / "absent.json")})
        self._client_env.start()
        (Path(self.home) / "config.json").write_text(json.dumps({"ledger": {"root": str(self.root)}}))

    def tearDown(self):
        self._client_env.stop()
        for path in [self.root, *self.root.rglob("*")]:
            path.chmod(stat.S_IRWXU)
        self.tmp.cleanup()
        super().tearDown()

    def opened_names(self, action):
        """Every path or path component opened while action runs."""
        names = []
        real_os_open, real_open = os.open, builtins.open

        def watched_os_open(path, *args, **kwargs):
            names.append(os.fsdecode(path))
            return real_os_open(path, *args, **kwargs)

        def watched_open(file, *args, **kwargs):
            if not isinstance(file, int):
                names.append(str(file))
            return real_open(file, *args, **kwargs)

        with mock.patch.object(os, "open", watched_os_open), \
                mock.patch.object(builtins, "open", watched_open), \
                mock.patch.object(io, "open", watched_open):
            action()
        return names

    def test_an_item_write_changes_only_the_lock_and_the_items(self):  # GT14
        tasks_before, top_before = tree_hash(self.root / "tasks"), {p.name for p in self.root.iterdir()}
        names = self.opened_names(lambda: ledger.close(ledger.open_item("commitment", "集計を送る"), "completed"))
        self.assertEqual(tree_hash(self.root / "tasks"), tasks_before)
        self.assertEqual({p.name for p in self.root.iterdir()} - top_before, {".lock", "items"})
        self.assertFalse([n for n in names if "tasks" in Path(n).parts or n == "tasks" or n.endswith("task.json")])

    def test_the_board_reads_items_and_changes_nothing(self):  # GT14
        item_id = ledger.open_item("decision_pending", "採用枠の配分", decider="p-self",
                                   options=[{"key": "A", "label": "案A", "cost": "代償A", "recommended": True},
                                            {"key": "B", "label": "案B", "cost": "代償B"},
                                            {"key": "keep", "label": "今のまま", "cost": "決まらない"}])
        before = tree_hash(self.root)
        built = {}
        names = self.opened_names(lambda: built.update(board.build(cos_reader.read({}))))
        self.assertEqual(tree_hash(self.root), before)
        self.assertEqual([i["id"] for i in built["columns"]["you"]], [item_id])
        self.assertFalse([n for n in names if "tasks" in Path(n).parts or n == "tasks" or n.endswith("task.json")])
