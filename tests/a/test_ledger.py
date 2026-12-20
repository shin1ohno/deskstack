"""Secretary ledger: lifecycle, fold, ordering, GT20 and GT26."""

import time
from unittest import mock

from tests.a import HomeTestCase, options
from deskstack import contracts, ids, ledger, store


class LedgerLifecycleTest(HomeTestCase):
    def test_open_update_close_folds_to_current_state(self):
        item_id = ledger.open_item("awaiting_reply", "見積りの返事待ち", counterpart="p-ogawa")
        self.set_now("2027-01-12T11:00:00+09:00")
        ledger.update(item_id, seen_at="2027-01-12T11:00:00+09:00")
        self.set_now("2027-01-12T12:00:00+09:00")
        ledger.close(item_id, "reply_received", result_link="mail:m-0412")
        item = ledger.fold()[item_id]
        self.assertEqual(item["state"], "done")
        self.assertTrue(item["closed"])
        self.assertEqual(item["close_reason"], "reply_received")
        self.assertEqual(item["seen_at"], "2027-01-12T11:00:00+09:00")
        self.assertEqual(item["closed_at"], "2027-01-12T12:00:00+09:00")
        self.assertEqual([e["op"] for e in store.read_all("ledger")], ["open", "update", "close"])

    def test_default_states_follow_the_kind(self):
        waiting = ledger.open_item("awaiting_reply", "返事待ち")
        working = ledger.open_item("light_worker", "下調べ")
        folded = ledger.fold()
        self.assertEqual(folded[waiting]["state"], "waiting")
        self.assertEqual(folded[working]["state"], "doing")

    def test_update_after_close_is_rejected_and_not_written(self):
        item_id = ledger.open_item("commitment", "集計を送る")
        ledger.close(item_id, "completed")
        lines = len(store.read_all("ledger"))
        with self.assertRaises(ledger.ClosedItem):
            ledger.update(item_id, state="doing")
        with self.assertRaises(ledger.ClosedItem):
            ledger.close(item_id, "completed")
        self.assertEqual(len(store.read_all("ledger")), lines)

    def test_update_of_unknown_item_is_rejected(self):
        with self.assertRaises(ledger.UnknownItem):
            ledger.update("it-20270112-ffff", state="doing")

    def test_kind_cannot_change(self):
        item_id = ledger.open_item("commitment", "集計を送る")
        with self.assertRaises(ledger.LedgerError):
            ledger.update(item_id, kind="tracking")

    def test_title_longer_than_120_is_rejected(self):
        with self.assertRaises(contracts.SchemaError):
            ledger.open_item("commitment", "あ" * 121)
        self.assertEqual(store.read_all("ledger"), [])

    def test_list_orders_by_due_then_updated(self):
        late = ledger.open_item("commitment", "遅い", due="2027-01-15T17:00:00+09:00")
        soon = ledger.open_item("commitment", "早い", due="2027-01-13T17:00:00+09:00")
        undated = ledger.open_item("commitment", "期限なし")
        self.assertEqual([i["item_id"] for i in ledger.list_items(state="todo")],
                         [soon, late, undated])

    def test_list_hides_closed_items_unless_asked(self):
        item_id = ledger.open_item("commitment", "済んだ")
        ledger.close(item_id, "completed")
        self.assertEqual(ledger.list_items(), [])
        self.assertEqual(len(ledger.list_items(include_closed=True)), 1)

    def test_drawn_id_already_in_use_is_not_reused(self):
        first = ledger.open_item("tracking", "一件目")
        drawn = iter([first, "it-20270112-beef"])
        with mock.patch.object(ids, "new", lambda prefix: next(drawn)):
            second = ledger.open_item("tracking", "二件目")
        self.assertEqual(second, "it-20270112-beef")
        self.assertEqual(len(ledger.fold()), 2)

    def test_fold_of_1000_items_is_under_one_second(self):
        for n in range(1000):
            store.append("ledger", {"v": 1, "at": "2027-01-12T10:00:00+09:00", "op": "open",
                                    "item_id": f"it-20270112-{n:04x}", "kind": "tracking",
                                    "title": f"追跡{n}", "state": "waiting"})
        started = time.perf_counter()
        folded = ledger.fold()
        elapsed = time.perf_counter() - started
        self.assertEqual(len(folded), 1000)
        self.assertLess(elapsed, 1.0)


class PendingDecisionTest(HomeTestCase):
    def test_owner_decision_goes_to_the_owner(self):
        item_id = ledger.open_item("decision_pending", "見積りの方針", decider="p-self",
                                   options=options())
        item = ledger.fold()[item_id]
        self.assertEqual((item["kind"], item["state"], item["next_action"]),
                         ("decision_pending", "needs-user", "choose"))

    def test_single_option_is_rejected(self):  # GT20
        with self.assertRaises(ledger.LedgerError) as caught:
            ledger.open_item("decision_pending", "見積りの方針", decider="p-self",
                             options=options(keys=("A", "keep")))
        self.assertEqual(caught.exception.gate, "GT20")
        self.assertEqual(store.read_all("ledger"), [])

    def test_missing_options_are_rejected(self):  # GT20
        with self.assertRaises(ledger.LedgerError):
            ledger.open_item("decision_pending", "見積りの方針", decider="p-self")

    def test_update_with_bad_options_is_rejected(self):  # GT20
        item_id = ledger.open_item("decision_pending", "見積りの方針", decider="p-self",
                                   options=options())
        with self.assertRaises(ledger.LedgerError):
            ledger.update(item_id, options=options(recommended=None))

    def test_someone_elses_decision_never_reaches_needs_user(self):  # GT26
        item_id = ledger.open_item("decision_pending", "見積りの方針", decider="p-aoki",
                                   options=options())
        item = ledger.fold()[item_id]
        self.assertNotEqual(item["state"], "needs-user")
        self.assertEqual(item["kind"], "reply_needed")
        self.assertEqual(item["counterpart"], "p-aoki")
        self.assertEqual(ledger.list_items(state="needs-user"), [])

    def test_decider_cannot_be_moved_to_someone_else(self):  # GT26
        item_id = ledger.open_item("decision_pending", "見積りの方針", decider="p-self",
                                   options=options())
        with self.assertRaises(ledger.LedgerError):
            ledger.update(item_id, decider="p-aoki")
