"""Status board columns (contracts/board.md) and the Agent Board output shape."""

import copy
import json
from pathlib import Path

from tests.a import HomeTestCase, options
from deskstack import board, contracts, ledger
from deskstack.cos_reader import CosRead

DUMP = json.loads((Path(__file__).parent / "data" / "cos-dump-small.json").read_text(encoding="utf-8"))


def cos_read(dump=DUMP, mode="dump_file"):
    return CosRead(mode, copy.deepcopy(dump), "2027-01-12T10:00:00+09:00")


def where(built):
    return {item["id"]: column for column, items in built["columns"].items() for item in items}


class CosColumnsTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.built = board.build(cos_read(), items={})
        self.columns = where(self.built)

    def test_needs_you_goes_to_you(self):
        self.assertEqual(self.columns[f"{0xa1:016x}"], "you")

    def test_working_and_stalled_rows_go_to_working(self):
        self.assertEqual(self.columns[f"{0xb1:016x}"], "working")
        self.assertEqual(self.columns[f"{0xb2:016x}"], "working")
        stalled = next(i for i in self.built["columns"]["working"] if i["id"] == f"{0xb2:016x}")
        self.assertTrue(stalled["stalled"])

    def test_waiting_row_goes_to_waiting(self):
        self.assertEqual(self.columns[f"{0xb3:016x}"], "waiting")

    def test_recent_done_goes_to_done_and_old_done_is_hidden(self):
        self.assertEqual(self.columns[f"{0xb4:016x}"], "done")
        self.assertNotIn(f"{0xb5:016x}", self.columns)

    def test_cancelled_is_hidden(self):
        self.assertNotIn(f"{0xb6:016x}", self.columns)

    def test_row_missing_a_field_goes_to_errors_and_the_rest_render(self):
        self.assertEqual([e["id"] for e in self.built["errors"]], [f"{0xb7:016x}"])
        self.assertEqual(len(self.columns), 5)

    def test_board_is_schema_valid(self):
        self.assertEqual(contracts.validate(self.built, contracts.load_schema("board")), [])
        self.assertEqual(self.built["sources"]["cos"]["dump_generated_at"], DUMP["generated_at"])

    def test_a_row_lands_in_one_column_only(self):
        ids = [item["id"] for items in self.built["columns"].values() for item in items]
        self.assertEqual(len(ids), len(set(ids)))


class SecretaryColumnsTest(HomeTestCase):
    def test_each_state_goes_to_its_column(self):
        decide = ledger.open_item("decision_pending", "見積りの方針", decider="p-self", options=options(),
                                  due="2027-01-13T17:00:00+09:00")
        commit = ledger.open_item("commitment", "集計を送る")
        wait = ledger.open_item("awaiting_reply", "小川さんの返事", counterpart="p-ogawa")
        done = ledger.open_item("commitment", "議事録を送る")
        ledger.close(done, "completed")
        columns = where(board.build(CosRead("absent", None, "2027-01-12T10:00:00+09:00")))
        self.assertEqual((columns[decide], columns[commit], columns[wait], columns[done]),
                         ("you", "working", "waiting", "done"))

    def test_others_decision_is_not_in_you(self):
        item = ledger.open_item("decision_pending", "値引きの可否", decider="p-aoki", options=options())
        columns = where(board.build(CosRead("absent", None, "2027-01-12T10:00:00+09:00")))
        self.assertEqual(columns[item], "waiting")

    def test_done_leaves_after_seven_days_or_when_folded(self):
        old = ledger.open_item("commitment", "古い")
        ledger.close(old, "completed")
        seen = ledger.open_item("commitment", "見た")
        ledger.close(seen, "completed")
        ledger.mark_seen(seen)
        self.set_now("2027-01-20T10:00:01+09:00")
        fresh = ledger.open_item("commitment", "新しい")
        ledger.close(fresh, "completed")
        columns = where(board.build(CosRead("absent", None, "2027-01-20T10:00:01+09:00")))
        self.assertNotIn(old, columns)
        self.assertNotIn(seen, columns)
        self.assertEqual(columns[fresh], "done")

    def test_mark_seen_refuses_an_open_item(self):
        item = ledger.open_item("commitment", "まだ")
        with self.assertRaises(ledger.LedgerError):
            ledger.mark_seen(item)

    def test_light_worker_silent_for_ten_minutes_is_stalled(self):
        item = ledger.open_item("light_worker", "下調べ")
        self.set_now("2027-01-12T10:10:00+09:00")
        working = board.build(CosRead("absent", None, ""))["columns"]["working"]
        self.assertTrue(next(i for i in working if i["id"] == item)["stalled"])

    def test_you_is_ordered_by_due(self):
        later = ledger.open_item("decision_pending", "後", decider="p-self", options=options(),
                                 due="2027-01-15T17:00:00+09:00")
        sooner = ledger.open_item("decision_pending", "先", decider="p-self", options=options(),
                                  due="2027-01-13T17:00:00+09:00")
        undated = ledger.open_item("draft_pending", "期限なし")
        you = board.build(CosRead("absent", None, ""))["columns"]["you"]
        self.assertEqual([i["id"] for i in you], [sooner, later, undated])


class RenderTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.item = ledger.open_item("decision_pending", "見積りの方針", decider="p-self",
                                     options=options())
        self.cos = cos_read()
        self.built = board.build(self.cos)

    def test_markdown_has_four_columns_and_the_sources_line(self):
        text = board.render_markdown(self.built)
        for name in ("### 利用者がやること (2)", "### 作業中 (2)", "### 終わったこと (1)",
                     "### 待っているもの (1)"):
            self.assertIn(name, text)
        self.assertIn("情報源: CoS（dump_file、2027-01-12T09:59:30+09:00 の dump）", text)

    def test_absent_cos_is_said_in_one_line(self):
        text = board.render_markdown(board.build(CosRead("absent", None, "")))
        self.assertIn("CoS なし", text)
        self.assertIn("### 作業中 (0)\n- なし", text)

    def test_agent_board_passes_the_cos_part_through_unchanged(self):
        merged = board.render_agent_board(self.built, self.cos)
        original = json.dumps(DUMP, sort_keys=True)
        cos_part = copy.deepcopy(merged)
        cos_part["groups"] = cos_part["groups"][:-1]
        cos_part["needs_you"] = [r for r in cos_part["needs_you"] if r["owner"] != "secretary"]
        self.assertEqual(json.dumps(cos_part, sort_keys=True), original)

    def test_agent_board_adds_one_secretary_group(self):
        merged = board.render_agent_board(self.built, self.cos)
        self.assertEqual(len(merged["groups"]), len(DUMP["groups"]) + 1)
        group = merged["groups"][-1]
        self.assertEqual((group["owner"], group["label"], group["tag"]),
                         ("secretary", "secretary", "secretary"))
        self.assertEqual([r["id"] for r in group["rows"]], [self.item])
        self.assertIn(self.item, [r["id"] for r in merged["needs_you"]])

    def test_agent_board_checklist_states_are_checklist_states(self):
        ledger.open_item("awaiting_reply", "返事待ち")
        merged = board.render_agent_board(board.build(self.cos), self.cos)
        states = {t["state"] for r in merged["groups"][-1]["rows"] for t in r["tasks"]["items"]}
        self.assertTrue(states <= {"todo", "doing", "done", "failed"})
