"""`deskstack ledger` writes nothing for a run that lost its turn (gate GT27)."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import ledger, store
from deskstack.commands import ledger as ledger_cmd
from deskstack.loops import lease


class RunNumberTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": holder.name, "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DESKSTACK_RUN", None)
        self.item = ledger.open_item("commitment", "見積もりを確認する")
        self.writes = (("open", "--kind", "commitment", "--title", "資料を送る"),
                       ("update", self.item, "--json", '{"title": "見積もりを直す"}'),
                       ("close", self.item, "--reason", "completed"))

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger_cmd.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_a_run_that_was_replaced_writes_nothing_and_still_reads(self):
        old = lease.acquire("L1", 15)["run"]
        lease.finish("L1", old, "failed")
        lease.acquire("L1", 15)
        before = store.read_all("ledger")
        os.environ["DESKSTACK_RUN"] = str(old)
        for argv in self.writes:
            with self.subTest(argv=argv):
                code, out, err = self.cli(*argv)
                self.assertEqual((code, out), (3, ""))
                self.assertIn("GT27", err)
        self.assertEqual(store.read_all("ledger"), before)
        code, out, _ = self.cli("show", self.item)
        self.assertEqual((code, json.loads(out)["title"]), (0, "見積もりを確認する"))
        self.assertEqual(self.cli("list")[0], 0)

    def test_the_current_run_writes(self):
        os.environ["DESKSTACK_RUN"] = str(lease.acquire("L1", 15)["run"])
        for argv in self.writes:
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv)[0], 0)
        self.assertEqual({i["title"]: i["closed"] for i in ledger.fold().values()},
                         {"見積もりを直す": True, "資料を送る": False})

    def test_the_owner_writes_while_a_run_is_in_progress(self):
        lease.acquire("L1", 15)
        for argv in self.writes:
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv)[0], 0)


if __name__ == "__main__":
    unittest.main()
