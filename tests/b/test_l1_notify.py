"""L1 step 6: when the owner is told, and that the same state is told once (GT03 through notices)."""

import unittest

from tests.b.data import AOKI, MORI, OGAWA, StateDir, event
from deskstack import clock, notices, store
from deskstack.loops import l1


def tomorrow_meetings():
    return [
        event("launch", "2027-01-13T10:00:00+09:00", "2027-01-13T11:00:00+09:00", "ローンチ判断",
              people=(OGAWA, AOKI), attachments=("launch-plan",)),
        event("sync", "2027-01-13T14:00:00+09:00", "2027-01-13T15:00:00+09:00", "顔合わせ", people=(MORI,)),
        event("focus", "2027-01-13T16:00:00+09:00", "2027-01-13T17:00:00+09:00", "作業", self_only=True),
    ]


def views_at(records, moment, day):
    views = l1.classify_events(records, clock.parse(moment), day)
    l1.triage(views)
    return views


class NotifyPlanTest(unittest.TestCase):
    def test_tomorrow_is_told_only_in_the_evening_batch(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            views = views_at(tomorrow_meetings(), "2027-01-12T10:00:00+09:00", "2027-01-13")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T10:00:00+09:00")), [])
            plan = l1.notify_plan(views, clock.parse("2027-01-12T17:00:00+09:00"))
        self.assertEqual([(p["event_id"], p["channel"]) for p in plan],
                         [("calendar:launch", "evening"), ("calendar:sync", "evening")])
        self.assertIn("ブリーフあり", plan[0]["line"])
        self.assertIn("読むだけ", plan[1]["line"])

    def test_batch_window_ends_after_one_interval(self):
        with StateDir():
            views = views_at(tomorrow_meetings(), "2027-01-12T17:30:00+09:00", "2027-01-13")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T17:30:00+09:00")), [])

    def test_new_meeting_within_three_hours_is_told_at_once(self):
        late = event("late", "2027-01-12T15:00:00+09:00", "2027-01-12T16:00:00+09:00", "B 社との打ち合わせ",
                     people=(OGAWA,), attachments=("quote",), updated_at="2027-01-12T13:00:00+09:00")
        with StateDir("2027-01-12T13:00:00+09:00"):
            views = views_at([late], "2027-01-12T13:00:00+09:00", "2027-01-12")
            plan = l1.notify_plan(views, clock.parse("2027-01-12T13:00:00+09:00"))
        self.assertEqual([(p["event_id"], p["channel"]) for p in plan], [("calendar:late", "immediate")])
        self.assertIn("15:00", plan[0]["line"])

    def test_same_day_meeting_further_away_waits_until_it_is_near(self):
        late = event("late", "2027-01-12T18:00:00+09:00", "2027-01-12T19:00:00+09:00", people=(OGAWA,),
                     updated_at="2027-01-12T12:00:00+09:00")
        with StateDir():
            views = views_at([late], "2027-01-12T13:00:00+09:00", "2027-01-12")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T13:00:00+09:00")), [])
            self.assertEqual(len(l1.notify_plan(views, clock.parse("2027-01-12T15:30:00+09:00"))), 1)

    def test_same_day_meeting_known_at_last_evening_batch_is_not_told_again(self):
        known = event("known", "2027-01-12T14:00:00+09:00", "2027-01-12T15:00:00+09:00", people=(OGAWA,),
                      updated_at="2027-01-11T16:59:00+09:00")
        with StateDir():
            views = views_at([known], "2027-01-12T13:00:00+09:00", "2027-01-12")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T13:00:00+09:00")), [])

    def test_second_run_in_the_same_state_tells_nothing(self):
        moment = "2027-01-12T17:00:00+09:00"
        with StateDir(moment):
            views = views_at(tomorrow_meetings(), moment, "2027-01-13")
            first = l1.notify_plan(views, clock.parse(moment))
            l1.record_plan(first, open_session=True)
            second = l1.notify_plan(views_at(tomorrow_meetings(), moment, "2027-01-13"), clock.parse(moment))
            self.assertEqual((len(first), second), (2, []))
            self.assertEqual(len(store.read_all("notices")), 2)

    def test_a_change_after_being_told_names_only_what_changed(self):
        moment = "2027-01-12T17:00:00+09:00"
        with StateDir(moment):
            records = tomorrow_meetings()
            views = views_at(records, moment, "2027-01-13")
            l1.record_plan(l1.notify_plan(views, clock.parse(moment)), open_session=True)
            previous = {v["event_id"]: v["facts"] for v in views}
            moved = event("sync", "2027-01-13T09:00:00+09:00", "2027-01-13T10:00:00+09:00", "顔合わせ",
                          people=(MORI,))
            later = "2027-01-13T08:00:00+09:00"
            plan = l1.notify_plan(views_at([records[0], moved], later, "2027-01-13"), clock.parse(later),
                                  previous_facts=previous)
        self.assertEqual([(p["event_id"], p["channel"]) for p in plan], [("calendar:sync", "immediate")])
        self.assertIn("時刻が変わりました", plan[0]["line"])
        self.assertNotIn("参加者", plan[0]["line"])

    def test_closed_session_queues_once_and_the_log_stays_empty(self):
        moment = "2027-01-12T17:00:00+09:00"
        with StateDir(moment):
            for _ in range(2):
                views = views_at(tomorrow_meetings(), moment, "2027-01-13")
                l1.record_plan(l1.notify_plan(views, clock.parse(moment)), open_session=False)
            self.assertEqual(store.read_all("notices"), [])
            queued = notices.pending()
        self.assertEqual(len(queued), 2)
        self.assertEqual({q["recheck"]["kind"] for q in queued}, {"event_upcoming"})

    def test_watch_period_says_no_change_without_recording_it(self):
        moment = "2027-01-12T10:00:00+09:00"
        with StateDir(moment):
            plan = l1.notify_plan([], clock.parse(moment),
                                  watch_until=clock.parse("2027-01-26T10:00:00+09:00"))
            l1.record_plan(plan, open_session=True)
            self.assertEqual([p["line"] for p in plan], ["L1: 変化なし"])
            self.assertEqual(store.read_all("notices"), [])
            after = l1.notify_plan([], clock.parse(moment), watch_until=clock.parse("2027-01-12T09:00:00+09:00"))
        self.assertEqual(after, [])

    def test_meetings_already_started_are_not_told(self):
        past = event("past", "2027-01-12T09:00:00+09:00", "2027-01-12T10:00:00+09:00", people=(OGAWA,),
                     attachments=("x",))
        with StateDir():
            views = views_at([past], "2027-01-12T10:00:00+09:00", "2027-01-12")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T10:00:00+09:00")), [])


if __name__ == "__main__":
    unittest.main()
