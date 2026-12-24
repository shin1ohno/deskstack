"""The commands of stream A write nothing for a run that lost its turn (gate GT27)."""

import contextlib
import io
import json
import multiprocessing
import os
import subprocess
import time
from pathlib import Path
from unittest import mock

from tests.a import HomeTestCase, fake_os
from deskstack import board, connectors, journal, ledger, store
from deskstack.commands import board as board_cmd
from deskstack.commands import decide as decide_cmd
from deskstack.commands import env as env_cmd
from deskstack.commands import journal as journal_cmd
from deskstack.commands import setup as setup_cmd
from deskstack.cos_reader import CosRead
from deskstack.loops import lease

FORK = multiprocessing.get_context("fork")
WAIT = 30  # seconds before a stuck process fails the test
RUBY = "deskstack.commands.board.subprocess.run"


def notify_together(barrier, results):
    """Child process: report the finished items at the same moment as the others."""
    shown = board.build(CosRead("absent", None, None, None))
    barrier.wait(timeout=WAIT)
    results.put(len(board.notify_finished(shown)))


class RunNumberTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        os.environ.pop("DESKSTACK_RUN", None)
        registry = mock.patch.dict(connectors.REGISTRY, {"fake": "tests.a.stub_connector:StubConnector"})
        registry.start()
        self.addCleanup(registry.stop)
        (Path(self.home) / "config.json").write_text(json.dumps(
            {"connector": "harness", "cos": {"board_rb": "/nowhere/board.rb"}}))
        fake_os.replace_for(self)
        self.item = ledger.open_item("tracking", "追跡")
        ledger.close(self.item, "completed")
        self.assertEqual(self.cli(env_cmd, "probe")[0], 0)
        self.assertEqual(self.cli(setup_cmd, "approve", "--source-ref", "前の会話")[0], 0)
        entry = json.dumps(journal.begin("user", subject="調べもの"))
        self.writes = (
            (decide_cmd, "record", "--decision", "案Aで進める", "--reason", "早い", "--source-kind", "conversation",
             "--source-ref", "今の会話"),
            (journal_cmd, "end", "--entry", entry, "--lane", "direct"),
            (env_cmd, "probe"),
            (setup_cmd, "ask"),
            (setup_cmd, "approve", "--source-ref", "今の会話"),
            (setup_cmd, "register"),
            (setup_cmd, "unregister"),
            (board_cmd, "--fold", self.item),
            (board_cmd, "--format", "agent-board-html"),
        )
        self.set_now("2027-01-12T10:05:00+09:00")  # so that a rewritten snapshot differs from the one before

    def cli(self, module, *argv):
        out, err = io.StringIO(), io.StringIO()
        page = subprocess.CompletedProcess([], 0, stdout="<html></html>", stderr="")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch(RUBY, return_value=page):
            code = module.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def written(self):
        """Every file of the state directory except the run files."""
        return {p.relative_to(self.home).as_posix(): p.read_bytes() for p in Path(self.home).rglob("*")
                if p.is_file() and p.relative_to(self.home).parts[0] != "runs"}

    def test_a_run_that_was_replaced_writes_nothing(self):
        old = lease.acquire("L1", 15)["run"]
        lease.finish("L1", old, "failed")
        lease.acquire("L1", 15)
        os.environ["DESKSTACK_RUN"] = str(old)
        for module, *argv in self.writes:
            with self.subTest(command=module.__name__, argv=argv):
                before = self.written()
                code, out, err = self.cli(module, *argv)
                self.assertEqual((code, out), (3, ""))
                self.assertIn("GT27", err)
                self.assertEqual(self.written(), before)

    def test_a_run_that_was_replaced_still_reads(self):
        os.environ["DESKSTACK_RUN"] = "7"
        for module, *argv in ((decide_cmd, "list"), (journal_cmd, "show"), (journal_cmd, "begin", "--origin", "user"),
                              (env_cmd, "show"), (setup_cmd, "settings"), (board_cmd, "--format", "json")):
            with self.subTest(command=module.__name__, argv=argv):
                self.assertEqual(self.cli(module, *argv)[0], 0)

    def assert_every_write_works(self):
        for module, *argv in self.writes:
            with self.subTest(command=module.__name__, argv=argv):
                before = self.written()
                self.assertEqual(self.cli(module, *argv)[0], 0)
                self.assertNotEqual(self.written(), before)

    def test_the_current_run_writes(self):
        os.environ["DESKSTACK_RUN"] = str(lease.acquire("L1", 15)["run"])
        self.assert_every_write_works()

    def test_the_owner_writes_while_a_run_is_in_progress(self):
        lease.acquire("L1", 15)
        self.assert_every_write_works()


class FinishedNoticeTest(HomeTestCase):
    def test_ten_processes_report_a_finished_item_once(self):
        # A slow write keeps the gap between check and record open. The forked processes inherit the patch.
        ledger.close(ledger.open_item("tracking", "追跡"), "completed")
        append = store.append

        def slow_append(name, obj):
            time.sleep(0.3)
            return append(name, obj)

        slow = mock.patch.object(store, "append", slow_append)
        slow.start()
        self.addCleanup(slow.stop)
        barrier, results = FORK.Barrier(10), FORK.Queue()
        workers = [FORK.Process(target=notify_together, args=(barrier, results)) for _ in range(10)]
        for worker in workers:
            worker.start()
        got = [results.get(timeout=WAIT) for _ in workers]
        for worker in workers:
            worker.join(WAIT)
        self.assertEqual(sorted(got), [0] * 9 + [1])
        self.assertEqual(len(store.read_all("notices")), 1)
