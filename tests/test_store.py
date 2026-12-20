"""GT01 (validate before append) and GT02 (append only)."""

import os
import tempfile
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401
from deskstack import contracts, store


def ledger_open(item_id="it-20270112-0001", title="見積りの返事待ち"):
    return {"v": 1, "at": "2027-01-12T10:00:00+09:00", "op": "open", "item_id": item_id,
            "kind": "awaiting_reply", "title": title, "state": "waiting"}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_valid_line_is_appended_and_read_back(self):
        store.append("ledger", ledger_open())
        self.assertEqual(store.read_all("ledger"), [ledger_open()])

    def test_invalid_line_is_not_written(self):  # GT01
        bad = ledger_open(title="x" * 121)
        with self.assertRaises(contracts.SchemaError):
            store.append("ledger", bad)
        self.assertEqual(store.read_all("ledger"), [])
        self.assertFalse(store.path("ledger").exists() and store.path("ledger").stat().st_size)

    def test_existing_lines_are_byte_identical_after_append(self):  # GT02
        store.append("ledger", ledger_open("it-20270112-0001"))
        before = store.path("ledger").read_bytes()
        store.append("ledger", ledger_open("it-20270112-0002"))
        after = store.path("ledger").read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual(len(store.read_all("ledger")), 2)

    def test_module_offers_no_rewrite_or_delete(self):  # GT02
        public = {name for name in vars(store) if not name.startswith("_")}
        for verb in ("rewrite", "delete", "truncate", "remove", "replace", "update"):
            self.assertFalse([n for n in public if verb in n.lower()], verb)

    def test_state_directory_is_private(self):
        nested = os.path.join(self.tmp.name, "nested")
        with mock.patch.dict(os.environ, {"DESKSTACK_HOME": nested}):
            store.home()
        self.assertEqual(os.stat(nested).st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
