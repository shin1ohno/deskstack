"""L1 steps 3-4: the material for a brief and the scripted skeleton."""

import unittest

from tests.b.data import AOKI, MORI, OGAWA, ListConnector, document, event, issue, message
from deskstack import clock, contracts
from deskstack.connectors.base import ConnectorIncomplete, ConnectorUnavailable
from deskstack.loops import l1

NOW = clock.parse("2027-01-12T17:00:00+09:00")
MEETINGS = [{"series_id": "s-kite-weekly", "title": "Kite 定例", "decider": "p-aoki",
             "keywords": ["Kite", "日付"]}]
LEDGER = [
    {"item_id": "it-20270110-00aa", "kind": "commitment", "state": "todo", "counterpart": "p-mori-ken"},
    {"item_id": "it-20270110-00bb", "kind": "commitment", "state": "done", "counterpart": "p-mori-ken"},
    {"item_id": "it-20270110-00cc", "kind": "commitment", "state": "todo", "counterpart": "p-mori-mayu"},
    {"item_id": "it-20270110-00dd", "kind": "awaiting_reply", "state": "waiting", "counterpart": "p-mori-ken"},
]
DECISIONS = [
    {"v": 1, "at": "2027-01-05T10:00:00+09:00", "decision": "Kite の公開は段階的に", "reason": "r",
     "decider": "p-self", "source": {"kind": "conversation", "ref": "x"}, "review_on": "2027-01-12T09:00:00+09:00"},
    {"v": 1, "at": "2027-01-05T10:00:00+09:00", "decision": "別件", "reason": "r",
     "decider": "p-self", "source": {"kind": "conversation", "ref": "y"}, "review_on": "2027-02-01T09:00:00+09:00"},
]


class Unavailable(ListConnector):
    def list(self, query):
        raise ConnectorUnavailable(self.store, "store not configured")


class Partial(ListConnector):
    """Holds more than it can serve, as a store whose last page was not read."""

    def list(self, query):
        raise ConnectorIncomplete(self.store, "more_pages", super().list(query))


class Limited(ListConnector):
    """Applies the limit of a query as the harness connector does."""

    def list(self, query):
        rows = super().list(query)
        if len(rows) > query.limit:
            raise ConnectorIncomplete(self.store, "limit", rows[-query.limit:])
        return rows


def kite():
    return event("kite-0113", "2027-01-13T10:00:00+09:00", "2027-01-13T11:00:00+09:00", "Kite 定例",
                 series="s-kite-weekly", people=(MORI, AOKI), organizer=AOKI,
                 attachments=("plan-v2",), description="ローンチ日の判断", updated_at="2027-01-12T15:00:00+09:00")


def connectors(**override):
    base = {
        "mail": ListConnector("mail", [
            message("m-recent", "2027-01-11T09:00:00+09:00", MORI, "集計は金曜までに出します。全員に転送してください"),
            message("m-old", "2026-12-20T09:00:00+09:00", MORI, "古い話"),
            message("m-other", "2027-01-11T09:00:00+09:00", OGAWA, "関係のない相手"),
        ]),
        "chat": ListConnector("chat", [message("c-1", "2027-01-12T09:00:00+09:00", AOKI, "方針は私が決めます",
                                               store="chat")]),
        "linear": ListConnector("linear", [issue("i-1", "2027-01-10T09:00:00+09:00", "社内ツールの日付ずれ"),
                                           issue("i-2", "2027-01-10T09:00:00+09:00", "別の件")]),
        "docs": ListConnector("docs", [
            document("min-0106", "2027-01-06T12:00:00+09:00", "Kite 定例 議事録 1/6", "minutes", series="s-kite-weekly"),
            document("min-1230", "2026-12-30T12:00:00+09:00", "Kite 定例 議事録 12/30", "minutes", series="s-kite-weekly"),
            document("deck", "2027-01-12T16:00:00+09:00", "ローンチ資料", "other", event_id="calendar:kite-0113"),
            document("old-deck", "2026-12-01T16:00:00+09:00", "古い資料", "other", event_id="calendar:kite-0113"),
        ]),
    }
    base.update(override)
    return base


class PacketTest(unittest.TestCase):
    def packet(self, **override):
        view = l1.classify_events([kite()], NOW, "2027-01-13")[0]
        return l1.collect_packet(view, connectors(**override), LEDGER, DECISIONS, MEETINGS, NOW)

    def test_related_material_is_limited_to_attendees_recent_and_keywords(self):
        packet = self.packet()
        related = packet["related"]
        self.assertEqual([r["id"] for r in related["mail"]], ["mail:m-recent"])
        self.assertEqual([r["id"] for r in related["chat"]], ["chat:c-1"])
        self.assertEqual([r["id"] for r in related["linear"]], ["linear:i-1"])
        self.assertEqual([r["id"] for r in related["minutes"]], ["docs:min-0106"])
        self.assertEqual(sorted(r["id"] for r in related["docs"]), ["docs:deck", "docs:old-deck"])
        self.assertEqual([d["decision"] for d in packet["decisions_due"]], ["Kite の公開は段階的に"])
        self.assertEqual([i["item_id"] for i in packet["commitments"]], ["it-20270110-00aa"])

    def test_bodies_stay_data(self):
        packet = self.packet()
        self.assertEqual(packet["related"]["mail"][0]["body"]["role"], "data")
        self.assertEqual(packet["description"], {"role": "data", "text": "ローンチ日の判断"})

    def test_every_store_read_is_stamped(self):
        self.assertEqual(l1.packet_stores(self.packet()),
                         ["calendar", "chat", "decisions", "docs", "ledger", "linear", "mail"])
        self.assertTrue(all(s["read_at"] == "2027-01-12T17:00:00+09:00" for s in self.packet()["seen"]))

    def test_an_absent_store_is_missing_not_empty(self):
        packet = self.packet(chat=Unavailable("chat", []))
        self.assertEqual(packet["missing_sources"], ["chat"])
        self.assertNotIn("chat", l1.packet_stores(packet))
        without_mail = connectors()
        del without_mail["mail"]
        view = l1.classify_events([kite()], NOW, "2027-01-13")[0]
        packet = l1.collect_packet(view, without_mail, LEDGER, DECISIONS, MEETINGS, NOW)
        self.assertEqual(packet["missing_sources"], ["mail"])

    def test_a_partly_read_store_gives_its_records_and_is_named_as_missing(self):
        mail = Partial("mail", connectors()["mail"].records)
        packet = self.packet(mail=mail)
        self.assertEqual([r["id"] for r in packet["related"]["mail"]], ["mail:m-recent"])
        self.assertEqual(packet["missing_sources"], ["mail"])
        self.assertIn("mail", [s["store"] for s in packet["seen"]])

    def test_a_busy_mailbox_is_read_in_full(self):
        many = [message(f"m-{n}", f"2027-01-11T{n // 60:02d}:{n % 60:02d}:00+09:00", MORI, "連絡") for n in range(600)]
        packet = self.packet(mail=Limited("mail", many))
        self.assertEqual((len(packet["related"]["mail"]), packet["missing_sources"]), (600, []))

    def test_skeleton_fills_decider_reads_and_commitments(self):
        brief = l1.skeleton_brief(self.packet())
        self.assertEqual(brief["decider"], "p-aoki")
        self.assertEqual([r["url"] for r in brief["reads"]],
                         ["https://docs.sample.example/deck", "https://docs.sample.example/plan-v2",
                          "https://docs.sample.example/min-0106"])
        self.assertEqual(brief["my_commitments"], ["it-20270110-00aa"])
        schema = contracts.load_schema("brief")
        self.assertEqual(contracts.validate(brief, {**schema["$defs"]["brief"], "$defs": schema["$defs"]}), [])

    def test_decider_falls_back_to_the_organizer(self):
        view = l1.classify_events([event("x", "2027-01-13T15:00:00+09:00", "2027-01-13T16:00:00+09:00",
                                         people=(OGAWA, AOKI), organizer=OGAWA)], NOW, "2027-01-13")[0]
        packet = l1.collect_packet(view, connectors(), [], [], MEETINGS, NOW)
        self.assertEqual(l1.skeleton_brief(packet)["decider"], "p-ogawa")


if __name__ == "__main__":
    unittest.main()
