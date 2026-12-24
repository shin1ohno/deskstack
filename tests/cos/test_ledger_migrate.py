"""The switch from ledger.jsonl to the unified ledger loses no change (contracts/board.md, "Item records").

Every value is Sample Co. data.
"""

import contextlib
import io
import json
import os
import tempfile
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


if __name__ == "__main__":
    unittest.main()
