"""GT15: no body text on the board; free text is cut to 120 characters."""

import copy
import json
from pathlib import Path

from tests.a import HomeTestCase
from deskstack import board, ledger
from deskstack.cos_reader import CosRead

DUMP = json.loads((Path(__file__).parent / "data" / "cos-dump-small.json").read_text(encoding="utf-8"))
BODY = "本文です。" + "体調の事情で来週は休みます。" * 20


class BoardNoBodyTest(HomeTestCase):
    def test_long_need_and_title_are_cut_and_body_is_absent(self):  # GT15
        dump = copy.deepcopy(DUMP)
        dump["needs_you"][0]["need"] = BODY
        dump["needs_you"][0]["last_report"] = {"text": BODY}
        dump["groups"][0]["rows"][0]["timeline"] = [{"at": "2027-01-12T09:00:00+09:00", "text": BODY}]
        ledger.open_item("commitment", "あ" * 120, checklist=[{"text": BODY[:200], "state": "todo"}])
        built = board.build(CosRead("dump_file", dump, "2027-01-12T10:00:00+09:00"))
        text = json.dumps(built, ensure_ascii=False) + board.render_markdown(built)
        self.assertNotIn(BODY, text)
        self.assertNotIn(BODY[:200], text)
        for items in built["columns"].values():
            for item in items:
                for value in item.values():
                    if isinstance(value, str):
                        self.assertLessEqual(len(value), 300)
                self.assertLessEqual(len(item["title"]), 120)
                self.assertLessEqual(len(item.get("next_action", "")), 120)

    def test_only_item_fields_are_kept(self):  # GT15
        built = board.build(CosRead("dump_file", copy.deepcopy(DUMP), ""))
        allowed = {"id", "source", "title", "state", "next_action", "due", "since", "counterpart",
                   "controller_tag", "link", "seen_at", "stalled"}
        for items in built["columns"].values():
            for item in items:
                self.assertTrue(set(item) <= allowed, set(item) - allowed)
