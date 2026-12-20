"""GT14: the CoS ledger is read only through the configured dump command or file."""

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
from deskstack import board, cos_reader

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
