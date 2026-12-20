"""A4 product helpers: decide, import_cos_decisions, redirect, recheck, note_awaiting,
due phrases, work-type hints, fork mark, finished notices and the people lookups."""

import json
import unittest

from tests.a import HomeTestCase, options
from deskstack import board, decisions, journal, ledger, people, routing, store
from deskstack.cos_reader import CosRead


class MemoryConnector:
    """Read-only records in memory, filtered like the fake connector by thread and person."""

    def __init__(self, records):
        self.store = "mail"
        self.records = records

    def get(self, record_id):
        return next((r for r in self.records if r["id"] == record_id), None)

    def list(self, query):
        out = []
        for r in self.records:
            if query.thread_id and r["data"].get("thread_id") != query.thread_id:
                continue
            if query.person_ids and r["people"]["from"]["person_id"] not in query.person_ids \
                    and not set(query.person_ids) & {p["person_id"] for p in r["people"].get("to", [])}:
                continue
            out.append(r)
        return out


def mail(record_id, sender, at, thread="t-1", to=()):
    return {"id": record_id, "at": at, "data": {"thread_id": thread},
            "people": {"from": {"person_id": sender}, "to": [{"person_id": p} for p in to]},
            "links": [{"rel": "self", "url": f"https://sample.example/mail/{record_id}"}]}


def foreign_decision():
    store.append("ledger", {"v": 1, "at": "2027-01-10T11:00:00+09:00", "op": "open",
                            "item_id": "it-20270110-a103", "kind": "decision_pending", "title": "見積り",
                            "state": "todo", "decider": "p-aoki", "options": options()})


class DecideTest(HomeTestCase):
    def test_decide_records_closes_and_drafts(self):
        item = ledger.open_item("decision_pending", "進め方", decider="p-self", options=options())
        result = decisions.decide(item, "B", "conv-1")
        self.assertEqual(result["decision"]["source"], {"kind": "conversation", "ref": "conv-1"})
        self.assertEqual(result["decision"]["item_id"], item)
        self.assertEqual(ledger.fold()[item]["close_reason"], "decided")
        self.assertEqual(result["draft"]["status"], "draft")

    def test_decide_refuses_closed_item_and_unknown_key(self):
        item = ledger.open_item("decision_pending", "進め方", decider="p-self", options=options())
        with self.assertRaises(ValueError):
            decisions.decide(item, "C", "conv-1")
        decisions.decide(item, "A", "conv-1")
        with self.assertRaises(ValueError):
            decisions.decide(item, "A", "conv-1")
        self.assertEqual(len(decisions.entries()), 1)

    def test_decide_refuses_someone_elses_decision(self):
        foreign_decision()
        with self.assertRaises(ValueError):
            decisions.decide("it-20270110-a103", "A", "conv-1")
        self.assertEqual(decisions.entries(), [])


DUMP = {"generated_at": "2027-01-12T10:00:00+09:00", "needs_you": [], "groups": [{"rows": [
    {"id": "a1b2c3d4e5f60001", "topic": "kite-date-fix 日付ずれ", "timeline": [
        {"at": "2027-01-12T09:20:00+09:00", "text": "owner decision: 修正は方針 B で"},
        {"at": "2027-01-12T09:40:00+09:00", "text": "owner note: 締め切りは来週でいい"}]}]}]}


class ImportCosDecisionsTest(HomeTestCase):
    def test_only_owner_decisions_once(self):
        added = decisions.import_cos_decisions(DUMP)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["source"],
                         {"kind": "cos_ledger", "ref": "a1b2c3d4e5f60001@2027-01-12T09:20:00+09:00"})
        self.assertIn("方針 B", added[0]["decision"])
        self.assertEqual(decisions.import_cos_decisions(DUMP), [])

    def test_note_is_not_a_decision(self):
        dump = json.loads(json.dumps(DUMP))
        dump["groups"][0]["rows"][0]["timeline"] = dump["groups"][0]["rows"][0]["timeline"][1:]
        self.assertEqual(decisions.import_cos_decisions(dump), [])


class RedirectTest(HomeTestCase):
    def test_foreign_decision_becomes_reply_needed(self):
        foreign_decision()
        mine = ledger.open_item("decision_pending", "自分の", decider="p-self", options=options())
        moved = ledger.redirect_foreign_decisions()
        self.assertEqual([m["from"] for m in moved], ["it-20270110-a103"])
        items = ledger.fold()
        self.assertEqual(items["it-20270110-a103"]["close_reason"], "superseded")
        new = items[moved[0]["to"]]
        self.assertEqual((new["kind"], new["counterpart"]), ("reply_needed", "p-aoki"))
        self.assertFalse(items[mine]["closed"])
        self.assertEqual(ledger.redirect_foreign_decisions(), [])


class RecheckTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.item = ledger.open_item("awaiting_reply", "集計", counterpart="p-mori-ken",
                                     since="2027-01-07T10:30:00+09:00",
                                     source={"kind": "record", "ref": "mail:ask"})

    def test_reply_from_counterpart_closes(self):
        conn = MemoryConnector([mail("mail:ask", "p-self", "2027-01-07T10:30:00+09:00"),
                                mail("mail:ack", "p-mori-ken", "2027-01-12T09:15:00+09:00")])
        checked = ledger.recheck_awaiting(conn)
        item = ledger.fold()[self.item]
        self.assertEqual(checked[0]["reply"], "mail:ack")
        self.assertEqual(item["close_reason"], "reply_received")
        self.assertEqual(item["seen_at"], "2027-01-12T10:00:00+09:00")
        self.assertTrue(item["result_link"].endswith("mail:ack"))

    def test_no_reply_or_other_sender_keeps_waiting(self):
        conn = MemoryConnector([mail("mail:ask", "p-self", "2027-01-07T10:30:00+09:00"),
                                mail("mail:cc", "p-hayashi", "2027-01-12T09:00:00+09:00", to=("p-mori-ken",)),
                                mail("mail:old", "p-mori-ken", "2027-01-06T09:00:00+09:00")])
        ledger.recheck_awaiting(conn)
        item = ledger.fold()[self.item]
        self.assertFalse(item["closed"])
        self.assertEqual(item["seen_at"], "2027-01-12T10:00:00+09:00")

    def test_closed_item_is_not_checked_again(self):
        ledger.close(self.item, "released")
        self.assertEqual(ledger.recheck_awaiting(MemoryConnector([])), [])


class NoteAwaitingTest(HomeTestCase):
    def test_updates_instead_of_duplicating(self):
        first = ledger.note_awaiting("p-mori-ken", "返事待ち", "2027-01-15T18:00:00+09:00",
                                     {"kind": "record", "ref": "chat:1"}, links=["https://sample.example/c/1"])
        second = ledger.note_awaiting("p-mori-ken", "返事待ち", "2027-01-16T18:00:00+09:00",
                                      {"kind": "record", "ref": "chat:2"}, links=["https://sample.example/c/2"])
        self.assertEqual(first, second)
        item = ledger.fold()[first]
        self.assertEqual(item["due"], "2027-01-16T18:00:00+09:00")
        self.assertEqual(item["links"][0], "https://sample.example/c/2")
        self.assertEqual(len(ledger.list_items(kind="awaiting_reply")), 1)


class DuePhraseTest(HomeTestCase):
    def test_phrases(self):  # 2027-01-12 is a Tuesday
        self.assertEqual(ledger.due_from_phrase("金曜まで"), "2027-01-15T18:00:00+09:00")
        self.assertEqual(ledger.due_from_phrase("来週水曜までに"), "2027-01-20T18:00:00+09:00")
        self.assertEqual(ledger.due_from_phrase("火曜まで"), "2027-01-12T18:00:00+09:00")
        self.assertIsNone(ledger.due_from_phrase("そのうち"))


class HintsTest(unittest.TestCase):
    def test_work_type_hints(self):
        cases = {"競合を調べて": "dig", "依頼文を書いて": "write", "論点を出して": "expand",
                 "打ち手を構造化して": "structure", "案を見直して": "review", "バグを直して PR まで": "develop",
                 "何かして": "dig"}
        for text, expected in cases.items():
            self.assertEqual(routing.guess_work_type(text), expected, text)

    def test_tag_hint(self):
        self.assertEqual(routing.guess_tags("明日の定例の準備"), ("meeting_prep",))
        self.assertEqual(routing.guess_tags("調べて"), ())


class ForkMarkTest(unittest.TestCase):
    def test_complete_or_refused(self):
        mark = journal.fork_mark("a1b2c3d4e5f60001", "cos:kite", "PR のリンク")
        self.assertEqual(set(mark), {"cos_task_id", "tab", "next_return"})
        with self.assertRaises(ValueError):
            journal.fork_mark("a1b2c3d4e5f60001", "", "PR のリンク")


class NotifyFinishedTest(HomeTestCase):
    def test_once_per_finished_item(self):
        item = ledger.open_item("tracking", "追跡")
        ledger.close(item, "completed", result_link="https://sample.example/r/1")
        absent = CosRead("absent", None, None, None)
        self.assertEqual(len(board.notify_finished(board.build(absent))), 1)
        self.assertEqual(board.notify_finished(board.build(absent)), [])
        self.assertEqual(len(store.read_all("notices")), 1)


class PeopleLookupTest(unittest.TestCase):
    def setUp(self):
        self.map = people.PeopleMap(
            people=({"person_id": "p-mori-ken", "display": "森 健", "kana": "もり けん"},
                    {"person_id": "p-mori-mayu", "display": "森 まゆ", "kana": "もり まゆ"}),
            meetings=({"series_id": "s-kite-weekly", "title": "Kite 定例", "decider": "p-aoki"},),
            aliases=({"phrase": "森さん", "refers_to": "p-mori-ken"},))

    def test_alias_wins_over_shared_family_name(self):
        self.assertEqual(len(self.map.resolve("森さん")), 2)
        self.assertEqual(self.map.resolve_one("森さん")["person_id"], "p-mori-ken")

    def test_ambiguous_without_alias(self):
        bare = people.PeopleMap(self.map.people, self.map.meetings, ())
        self.assertIsNone(bare.resolve_one("森さん"))

    def test_meeting_in_sentence(self):
        self.assertEqual(self.map.meeting_in("Kite 定例って何曜日だっけ？")["series_id"], "s-kite-weekly")
        self.assertIsNone(self.map.meeting_in("雑談"))


if __name__ == "__main__":
    unittest.main()
