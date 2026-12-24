"""Secretary ledger: lifecycle, fold, ordering, GT20 and GT26, row versions, the unified ledger."""

import json
import os
import time
from pathlib import Path
from unittest import mock

from tests.a import HomeTestCase, options
from deskstack import contracts, ids, ledger, outbound, store

import ledger_model  # the unified ledger's kernel (skills/chief-of-staff/scripts), on sys.path via ledger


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


def v1(at, op, item_id, **fields):
    return {"v": 1, "at": at, "op": op, "item_id": item_id, **fields}


class RowVersionTest(HomeTestCase):
    def test_written_rows_are_version_2_kernel_item_events(self):
        item_id = ledger.open_item("commitment", "集計を送る", task_id="00000000000000b1")
        self.set_now("2027-01-12T11:00:00+09:00")
        ledger.update(item_id, state="doing")
        ledger.close(item_id, "completed")
        ledger.mark_seen(item_id)
        rows = store.read_all("ledger")
        self.assertEqual([(r["v"], r["record"], r["op"], r["seq"]) for r in rows],
                         [(2, "item", "open", 1), (2, "item", "update", 2), (2, "item", "close", 3),
                          (2, "item", "seen", 4)])
        # A version 2 row is the kernel's item event written flat; the kernel folds it to the same item.
        events = [{"record": "item", "type": "item-" + r["op"], "item_id": r["item_id"], "seq": r["seq"],
                   "at": r["at"], "fields": {k: v for k, v in r.items()
                                             if k not in ("v", "record", "at", "op", "item_id", "seq")}}
                  for r in rows]
        self.assertEqual(ledger_model.project_item(events), ledger.fold()[item_id])
        self.assertEqual(ledger.fold()[item_id]["task_id"], "00000000000000b1")
        self.assertTrue(ledger.fold()[item_id]["seen_folded"])

    def test_version_1_rows_fold_as_before(self):
        rows = [
            v1("2027-01-10T09:00:00+09:00", "open", "it-20270110-0001", kind="commitment",
               title="見積りを送る", state="todo", since="2027-01-10T09:00:00+09:00"),
            v1("2027-01-10T10:00:00+09:00", "update", "it-20270110-0001", state="doing",
               due="2027-01-11T18:00:00+09:00"),
            v1("2027-01-10T11:00:00+09:00", "open", "it-20270110-0001", kind="tracking", title="二度目"),
            v1("2027-01-10T12:00:00+09:00", "close", "it-20270110-0001", state="done",
               close_reason="completed"),
            v1("2027-01-10T13:00:00+09:00", "update", "it-20270110-0001", state="doing"),
            v1("2027-01-10T14:00:00+09:00", "update", "it-20270110-0001", next_action="none"),
            v1("2027-01-10T15:00:00+09:00", "update", "it-20270110-ffff", state="doing"),
        ]
        for row in rows:
            store.append("ledger", row)
        expected = {"it-20270110-0001": {
            "item_id": "it-20270110-0001", "kind": "commitment", "title": "見積りを送る", "state": "done",
            "since": "2027-01-10T09:00:00+09:00", "opened_at": "2027-01-10T09:00:00+09:00",
            "updated_at": "2027-01-10T12:00:00+09:00", "closed": True, "due": "2027-01-11T18:00:00+09:00",
            "close_reason": "completed", "closed_at": "2027-01-10T12:00:00+09:00", "seen_folded": True}}
        # Key order too: `deskstack ledger list` prints the fold as it is.
        self.assertEqual(json.dumps(ledger.fold(), ensure_ascii=False), json.dumps(expected, ensure_ascii=False))

    def test_a_write_to_a_version_1_item_continues_its_events(self):
        store.append("ledger", v1("2027-01-10T09:00:00+09:00", "open", "it-20270110-0002",
                                  kind="awaiting_reply", title="返事待ち", state="waiting"))
        store.append("ledger", v1("2027-01-10T10:00:00+09:00", "update", "it-20270110-0002",
                                  seen_at="2027-01-10T10:00:00+09:00"))
        ledger.update("it-20270110-0002", due="2027-01-14T18:00:00+09:00")
        last = store.read_all("ledger")[-1]
        self.assertEqual((last["v"], last["op"], last["seq"]), (2, "update", 3))
        item = ledger.fold()["it-20270110-0002"]
        self.assertEqual((item["due"], item["seen_at"]), ("2027-01-14T18:00:00+09:00", "2027-01-10T10:00:00+09:00"))

    def test_outbound_still_closes_its_draft_item_after_a_version_2_update(self):
        draft = outbound.propose("chat_post", {"channel_id": "c-kite"}, {"text": "共有します"},
                                 "共有の約束", {"kind": "conversation", "ref": "2027-01-12T10:00:00+09:00"})
        [opened] = store.read_all("ledger")
        ledger.update(opened["item_id"], due="2027-01-13T18:00:00+09:00")
        outbound.mark(draft["id"], "approved")
        item = ledger.fold()[opened["item_id"]]
        self.assertEqual((item["closed"], item["close_reason"], item["due"]),
                         (True, "decided", "2027-01-13T18:00:00+09:00"))

    def test_a_version_2_row_without_its_seq_is_refused(self):
        with self.assertRaises(contracts.SchemaError):
            store.append("ledger", {"v": 2, "record": "item", "at": "2027-01-12T10:00:00+09:00", "op": "open",
                                    "item_id": "it-20270112-0003", "kind": "tracking", "title": "追跡"})
        self.assertEqual(store.read_all("ledger"), [])


class UnifiedLedgerTest(HomeTestCase):
    """config.json ledger.root: items live in the unified ledger at that root (contracts/board.md)."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.home) / "unified"
        self.root.mkdir(mode=0o700)
        self.client = Path(self.home) / "client-config.json"   # absent unless a test writes it
        self._client_env = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.client)})
        self._client_env.start()
        self.configure(str(self.root))

    def tearDown(self):
        self._client_env.stop()
        super().tearDown()

    def configure(self, root):
        (Path(self.home) / "config.json").write_text(json.dumps({"ledger": {"root": root}}), encoding="utf-8")

    def unified_events(self):
        log = self.root / "items" / "events.jsonl"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def test_new_items_open_in_the_unified_ledger(self):
        item_id = ledger.open_item("commitment", "集計を送る")
        ledger.close(item_id, "completed")
        self.assertEqual(store.read_all("ledger"), [])
        self.assertEqual([(e["type"], e["item_id"]) for e in self.unified_events()],
                         [("item-open", item_id), ("item-close", item_id)])
        self.assertEqual(ledger.fold()[item_id]["state"], "done")

    def test_an_item_only_ledger_jsonl_holds_keeps_its_events_there(self):
        store.append("ledger", v1("2027-01-10T09:00:00+09:00", "open", "it-20270110-0004",
                                  kind="tracking", title="前からの追跡", state="waiting"))
        new = ledger.open_item("commitment", "新しい約束")
        ledger.update("it-20270110-0004", state="doing")
        self.assertEqual([r["op"] for r in store.read_all("ledger")], ["open", "update"])
        self.assertEqual([e["item_id"] for e in self.unified_events()], [new])
        folded = ledger.fold()
        self.assertEqual((folded["it-20270110-0004"]["state"], folded[new]["title"]), ("doing", "新しい約束"))

    def test_the_unified_record_wins_when_both_hold_an_item(self):
        item_id = ledger.open_item("commitment", "台帳の記録")
        opened = self.unified_events()[0]
        store.append("ledger", {"v": 2, "record": "item", "at": opened["at"], "op": "open", "item_id": item_id,
                                "seq": 1, **opened["fields"]})   # the row that the import read
        ledger.update(item_id, title="台帳の新しい記録")
        self.assertEqual(ledger.fold()[item_id]["title"], "台帳の新しい記録")

    def test_another_item_under_the_same_id_is_refused_not_hidden(self):
        item_id = ledger.open_item("commitment", "台帳の記録")
        store.append("ledger", v1("2027-01-10T09:00:00+09:00", "open", item_id, kind="commitment",
                                  title="別の約束", state="todo"))
        with self.assertRaisesRegex(ledger.LedgerError, item_id):
            ledger.fold()

    def test_a_missing_root_is_refused_and_never_created(self):
        absent = self.root / "absent"
        self.configure(str(absent))
        with self.assertRaises(ledger.LedgerError):
            ledger.open_item("commitment", "書けない")
        with self.assertRaises(ledger.LedgerError):
            ledger.fold()
        self.assertFalse(absent.exists())
        self.assertEqual(store.read_all("ledger"), [])

    def test_a_relative_root_is_refused(self):
        self.configure(os.path.relpath(self.root))  # names the same directory, from the cwd
        with self.assertRaises(ledger.LedgerError):
            ledger.fold()

    def test_a_work_config_that_enables_the_item_mirror_writes_nothing(self):
        self.client.write_text(json.dumps({"boundary": "work", "backend": "files", "items": "metadata",
                                           "ledger_root": str(self.root)}), encoding="utf-8")
        with self.assertRaises(ledger.LedgerError):
            ledger.open_item("commitment", "送らない")
        self.assertEqual(self.unified_events(), [])
        self.assertEqual(store.read_all("ledger"), [])
