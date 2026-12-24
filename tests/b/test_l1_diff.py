"""L1 step 1: each meeting of the target day is compared with the previous one of its series."""

import unittest
from datetime import date

from tests.b.data import AOKI, MORI, OGAWA, event
from deskstack import clock
from deskstack.loops import l1

NOW = clock.parse("2027-01-12T17:00:00+09:00")
DAY = "2027-01-13"


def weekly(local_id, day, *, hour="10:00", end="11:00", **kw):
    kw.setdefault("series", "s-kite-weekly")
    kw.setdefault("people", (MORI, AOKI))
    kw.setdefault("description", "Kite の進み具合")
    return event(local_id, f"{day}T{hour}:00+09:00", f"{day}T{end}:00+09:00", "Kite 定例", **kw)


class ClassifyTest(unittest.TestCase):
    def change_of(self, today, *history, missing=()):
        views = l1.classify_events([*history, today], NOW, DAY, [date.fromisoformat(day) for day in missing])
        self.assertEqual(len(views), 1)
        return views[0]["change"]

    def test_unchanged_recurring(self):
        self.assertEqual(self.change_of(weekly("k2", DAY), weekly("k1", "2027-01-06")), "unchanged_recurring")

    def test_new_meeting_without_series_or_history(self):
        self.assertEqual(self.change_of(event("x", f"{DAY}T15:00:00+09:00", f"{DAY}T16:00:00+09:00",
                                               people=(OGAWA,))), "new")
        self.assertEqual(self.change_of(weekly("k2", DAY)), "new")

    def test_materials_added(self):
        self.assertEqual(self.change_of(weekly("k2", DAY, attachments=("plan-v2",)),
                                        weekly("k1", "2027-01-06")), "materials_added")

    def test_same_attachment_as_last_time_is_not_new_material(self):
        self.assertEqual(self.change_of(weekly("k2", DAY, attachments=("plan",)),
                                        weekly("k1", "2027-01-06", attachments=("plan",))),
                         "unchanged_recurring")

    def test_agenda_changed(self):
        self.assertEqual(self.change_of(weekly("k2", DAY, description="ローンチ日の判断"),
                                        weekly("k1", "2027-01-06")), "agenda_changed")

    def test_attendees_changed(self):
        self.assertEqual(self.change_of(weekly("k2", DAY, people=(MORI, AOKI, OGAWA)),
                                        weekly("k1", "2027-01-06")), "attendees_changed")

    def test_time_changed(self):
        self.assertEqual(self.change_of(weekly("k2", DAY, hour="16:00", end="17:00"),
                                        weekly("k1", "2027-01-06")), "time_changed")

    def test_self_only(self):
        self.assertEqual(self.change_of(event("focus", f"{DAY}T13:00:00+09:00", f"{DAY}T14:00:00+09:00",
                                               self_only=True)), "self_only")

    def test_a_meeting_whose_attendees_the_source_left_out_is_not_self_only(self):
        big = event("all-hands", f"{DAY}T13:00:00+09:00", f"{DAY}T14:00:00+09:00", "全社会", people=())
        self.assertEqual(self.change_of(big), "new")

    def test_declined(self):
        self.assertEqual(self.change_of(weekly("k2", DAY, self_response="declined", attachments=("a",)),
                                        weekly("k1", "2027-01-06")), "declined")

    def test_compares_with_the_latest_earlier_meeting_of_the_series(self):
        older = weekly("k0", "2026-12-30", description="古い議題")
        last = weekly("k1", "2027-01-06")
        self.assertEqual(self.change_of(weekly("k2", DAY), older, last), "unchanged_recurring")

    def test_a_missing_day_since_the_earlier_meeting_makes_the_comparison_unknown(self):
        last = weekly("k1", "2027-01-06")
        for day, change in (("2027-01-05", "unchanged_recurring"), ("2027-01-06", "unknown"), ("2027-01-11", "unknown")):
            with self.subTest(day):
                self.assertEqual(self.change_of(weekly("k2", DAY), last, missing=[day]), change)
        self.assertEqual(self.change_of(weekly("k2", DAY, attachments=("plan",)), last, missing=["2027-01-08"]), "unknown")

    def test_no_earlier_meeting_and_a_missing_day_is_unknown(self):
        self.assertEqual(self.change_of(weekly("k2", DAY), missing=["2027-01-05"]), "unknown")

    def test_a_missing_day_does_not_matter_where_nothing_is_compared(self):
        missing = ["2027-01-08"]
        self.assertEqual(self.change_of(weekly("k2", DAY, series=None), missing=missing), "new")
        self.assertEqual(self.change_of(weekly("k2", DAY, self_response="declined"), missing=missing), "declined")
        self.assertEqual(self.change_of(weekly("k2", DAY, self_only=True), missing=missing), "self_only")

    def test_only_meetings_of_the_target_day_in_start_order(self):
        records = [weekly("k1", "2027-01-06"), weekly("k3", "2027-01-14"),
                   event("b", f"{DAY}T15:00:00+09:00", f"{DAY}T16:00:00+09:00"),
                   event("a", f"{DAY}T09:00:00+09:00", f"{DAY}T09:30:00+09:00"),
                   event("c", f"{DAY}T12:00:00+09:00", f"{DAY}T13:00:00+09:00", status="cancelled")]
        self.assertEqual([v["event_id"] for v in l1.classify_events(records, NOW, DAY)],
                         ["calendar:a", "calendar:b"])

    def test_changed_fields_names_what_differs(self):
        before = l1.event_facts(weekly("k2", DAY))
        after = l1.event_facts(weekly("k2", DAY, hour="16:00", end="17:00", attachments=("x",)))
        self.assertEqual(l1.changed_fields(before, after), ["time", "materials"])


if __name__ == "__main__":
    unittest.main()
