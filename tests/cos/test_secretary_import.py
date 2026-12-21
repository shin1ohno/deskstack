"""ledger_import --from secretary against the ledger.jsonl that deskstack's secretary writes.

The kernel's own tests (skills/chief-of-staff/scripts/test_ledger_items.py) import hand-written rows; they run in
the setup checkout, where lib/deskstack is absent. These tests let lib/deskstack/ledger.py write the rows, so a
change to the secretary's row format that the import does not read fails here. Every value is Sample Co. data.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import ids, ledger, store

import ledger_import  # the kernel (skills/chief-of-staff/scripts), on sys.path via deskstack.ledger  # noqa: E402
import ledger_store  # noqa: E402

OPTIONS = [{"key": "A", "label": "Sample Co. plan A", "cost": "one day", "recommended": True},
           {"key": "B", "label": "Sample Co. plan B", "cost": "two days"},
           {"key": "keep", "label": "Keep as is", "cost": "none"}]


class SecretaryImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {
            "DESKSTACK_HOME": str(self.home), "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00", "DESKSTACK_SEED": "1",
            "COS_LEDGER_CONFIG": str(self.home / "no-client-config.json")})
        env.start()
        self.addCleanup(env.stop)
        ids.reset()
        self.addCleanup(ids.reset)

    def at(self, clock):
        os.environ["DESKSTACK_NOW"] = f"2027-01-12T{clock}:00+09:00"

    def import_into_empty_root(self):
        root = self.home / "unified"
        root.mkdir(mode=0o700)
        receipt = ledger_import.import_secretary(store.path("ledger"), ledger_import.open_item_target(f"files:{root}"))
        return receipt, ledger_store.open_items(root).items()

    def test_a_ledger_the_secretary_wrote_imports_with_the_items_it_reads(self):
        invoice = ledger.open_item("commitment", "Sample Co. invoice")
        self.at("10:10")
        ledger.update(invoice, state="doing", due="2027-01-15T18:00:00+09:00")
        self.at("10:20")
        ledger.close(invoice, "completed")
        self.at("10:30")
        ledger.mark_seen(invoice)
        answer = ledger.open_item("awaiting_reply", "Sample Co. answer", counterpart="p-sample-buyer")
        plan = ledger.open_item("decision_pending", "Sample Co. plan", decider="p-self", options=OPTIONS)
        rows = store.read_all("ledger")
        self.assertEqual(sorted({(row["v"], row["op"]) for row in rows}),
                         [(2, "close"), (2, "open"), (2, "seen"), (2, "update")])
        want = ledger.fold()
        receipt, have = self.import_into_empty_root()
        self.assertEqual(receipt, {"items": 3, "events": 6, "skipped": 0})
        self.assertEqual(sorted(have), sorted([invoice, answer, plan]))
        self.assertEqual(have, want)

    def test_a_ledger_with_version_1_rows_before_version_2_rows_imports_whole(self):
        # A host that ran the secretary before it wrote version 2 rows holds version 1 rows first.
        store.append("ledger", {"v": 1, "at": "2027-01-10T09:00:00+09:00", "op": "open",
                                "item_id": "it-20270110-00a1", "kind": "tracking", "title": "Sample Co. order",
                                "state": "waiting"})
        store.append("ledger", {"v": 1, "at": "2027-01-10T09:30:00+09:00", "op": "update",
                                "item_id": "it-20270110-00a1", "next_action": "read"})
        ledger.update("it-20270110-00a1", state="doing")
        ledger.close("it-20270110-00a1", "completed")
        draft = ledger.open_item("commitment", "Sample Co. reply")
        self.assertEqual([row["v"] for row in store.read_all("ledger")], [1, 1, 2, 2, 2])
        want = ledger.fold()
        receipt, have = self.import_into_empty_root()
        self.assertEqual(receipt, {"items": 2, "events": 5, "skipped": 0})
        self.assertEqual(sorted(have), sorted(["it-20270110-00a1", draft]))
        self.assertEqual(have, want)


if __name__ == "__main__":
    unittest.main()
