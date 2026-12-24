"""GT24: thin meetings (self-only, declined, unchanged recurring) never get a brief."""

import unittest

from tests.b.data import AOKI, MORI, OGAWA, event
from deskstack import clock, contracts
from deskstack.loops import l1

NOW = clock.parse("2027-01-12T17:00:00+09:00")
DAY = "2027-01-13"


def day_of_five():
    """The U4-1 shape: new with material, material added, unchanged 1on1, self-only, declined."""
    return [
        event("one-on-one-0106", "2027-01-06T11:00:00+09:00", "2027-01-06T11:30:00+09:00", "1on1",
              series="s-mori-1on1"),
        event("numbers-0106", "2027-01-06T15:00:00+09:00", "2027-01-06T16:00:00+09:00", "数字レビュー",
              series="s-numbers", people=(MORI, AOKI)),
        event("launch", f"{DAY}T10:00:00+09:00", f"{DAY}T11:00:00+09:00", "ローンチ判断",
              people=(OGAWA, AOKI), organizer=AOKI, attachments=("launch-plan",)),
        event("one-on-one-0113", f"{DAY}T11:00:00+09:00", f"{DAY}T11:30:00+09:00", "1on1",
              series="s-mori-1on1"),
        event("focus", f"{DAY}T13:00:00+09:00", f"{DAY}T15:00:00+09:00", "作業", self_only=True),
        event("numbers-0113", f"{DAY}T15:00:00+09:00", f"{DAY}T16:00:00+09:00", "数字レビュー",
              series="s-numbers", people=(MORI, AOKI), attachments=("q4-numbers",)),
        event("vendor", f"{DAY}T17:00:00+09:00", f"{DAY}T18:00:00+09:00", "ベンダー説明会",
              self_response="declined"),
    ]


class UnknownComparisonTest(unittest.TestCase):
    def test_a_meeting_that_could_not_be_compared_is_never_left_out(self):
        for attachments, expected in (((), "read_only"), (("plan",), "prepare")):
            records = [event("a", "2027-01-06T11:00:00+09:00", "2027-01-06T12:00:00+09:00", series="s-a"),
                       event("b", f"{DAY}T11:00:00+09:00", f"{DAY}T12:00:00+09:00", series="s-a", attachments=attachments)]
            [row], question = l1.triage(l1.classify_events(records, NOW, DAY, [NOW.date().replace(day=8)]))
            self.assertEqual((row["class"], row["why"], question is None), (expected, "unknown", False))


class TriageTest(unittest.TestCase):
    def setUp(self):
        self.views = l1.classify_events(day_of_five(), NOW, DAY)
        self.rows, self.question = l1.triage(self.views)
        self.by_id = {r["event_id"]: r for r in self.rows}

    def test_only_meetings_with_new_material_are_prepared(self):
        self.assertEqual(sorted(i for i, r in self.by_id.items() if r["class"] == "prepare"),
                         ["calendar:launch", "calendar:numbers-0113"])

    def test_thin_meetings_get_no_brief(self):
        for event_id, why in (("calendar:one-on-one-0113", "unchanged_recurring"),
                              ("calendar:focus", "self_only"), ("calendar:vendor", "declined")):
            self.assertEqual((self.by_id[event_id]["class"], self.by_id[event_id]["why"]), ("no_brief", why))

    def test_owner_choice_cannot_turn_a_thin_meeting_into_a_brief(self):
        rows, _ = l1.triage(self.views, {"calendar:one-on-one-0113": "prepare"})
        self.assertEqual({r["event_id"]: r["class"] for r in rows}["calendar:one-on-one-0113"], "no_brief")

    def test_owner_choice_to_skip_is_recorded_as_user_choice(self):
        rows, _ = l1.triage(self.views, {"calendar:launch": "skip"})
        row = {r["event_id"]: r for r in rows}["calendar:launch"]
        self.assertEqual((row["class"], row["why"]), ("skip", "user_choice"))

    def test_one_question_with_a_recommendation_and_keep(self):
        options = self.question["options"]
        self.assertEqual([o["key"] for o in options], ["A", "B", "keep"])
        self.assertEqual([o["key"] for o in options if o.get("recommended")], ["A"])
        self.assertTrue(all(o["cost"] for o in options))
        doc = {"v": 1, "run_at": "2027-01-12T17:00:00+09:00", "for_date": DAY, "trigger": "evening_batch",
               "triage": self.rows, "triage_question": self.question, "briefs": [],
               "seen": [{"store": "calendar", "read_at": "2027-01-12T17:00:00+09:00"}]}
        self.assertEqual(contracts.validate(doc, contracts.load_schema("brief")), [])

    def test_no_question_when_every_meeting_is_thin(self):
        thin = [v for v in self.views if v["change"] in ("self_only", "declined", "unchanged_recurring")]
        _, question = l1.triage(thin)
        self.assertIsNone(question)


if __name__ == "__main__":
    unittest.main()
