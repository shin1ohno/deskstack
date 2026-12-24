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


class UnknownComparisonTest(unittest.TestCase):
    def test_a_told_meeting_is_not_told_again_because_a_day_became_unreadable(self):
        now = clock.parse("2027-01-12T17:00:00+09:00")
        records = [event("a", "2027-01-06T10:00:00+09:00", "2027-01-06T11:00:00+09:00", "定例", series="s-a"),
                   event("b", "2027-01-13T10:00:00+09:00", "2027-01-13T11:00:00+09:00", "定例", series="s-a",
                         description="新しい議題")]
        with StateDir(now.isoformat()):
            views = views_at(records, now.isoformat(), "2027-01-13")
            l1.record_plan(l1.notify_plan(views, now), open_session=True)
            told = {view["event_id"]: view["facts"] for view in views}
            later = l1.classify_events(records, now, "2027-01-13", [now.date().replace(day=8)])
            l1.triage(later)
            self.assertEqual((views[0]["class"], later[0]["class"]), ("prepare", "read_only"))
            self.assertEqual(l1.notify_plan(later, now, previous_facts=told), [])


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

    def test_a_late_evening_run_still_tells_tomorrow(self):
        late = "2027-01-12T22:40:00+09:00"
        with StateDir(late):
            plan = l1.notify_plan(views_at(tomorrow_meetings(), late, "2027-01-13"), clock.parse(late))
        self.assertEqual([p["channel"] for p in plan], ["evening", "evening"])

    def test_friday_evening_prepares_and_tells_monday(self):
        friday = clock.parse("2027-01-15T17:00:00+09:00")
        monday = event("mon", "2027-01-18T10:00:00+09:00", "2027-01-18T11:00:00+09:00", "週次", people=(MORI,))
        self.assertEqual(l1.target_date(friday).isoformat(), "2027-01-18")
        with StateDir(friday.isoformat()):
            plan = l1.notify_plan(views_at([monday], friday.isoformat(), "2027-01-18"), friday)
        self.assertEqual([(p["event_id"], p["channel"]) for p in plan], [("calendar:mon", "evening")])
        self.assertTrue(plan[0]["line"].startswith("01/18 10:00"), plan[0]["line"])

    def test_a_weekend_run_prepares_and_tells_monday_at_any_hour(self):
        monday = event("mon", "2027-01-18T09:00:00+09:00", "2027-01-18T10:00:00+09:00", "週次", people=(MORI,))
        for moment in ("2027-01-16T11:00:00+09:00", "2027-01-17T20:00:00+09:00"):
            with self.subTest(moment=moment), StateDir(moment):
                self.assertEqual(l1.target_date(clock.parse(moment)).isoformat(), "2027-01-18")
                plan = l1.notify_plan(views_at([monday], moment, "2027-01-18"), clock.parse(moment))
                self.assertEqual([(p["event_id"], p["channel"]) for p in plan], [("calendar:mon", "evening")])

    def test_the_whole_day_is_told_in_the_morning_when_no_run_covered_it(self):
        known = event("known", "2027-01-12T18:00:00+09:00", "2027-01-12T19:00:00+09:00", "顔合わせ", people=(OGAWA,),
                      updated_at="2027-01-08T09:00:00+09:00")
        now = "2027-01-12T09:00:00+09:00"
        with StateDir(now):
            views = views_at([known], now, "2027-01-12")
            missed = l1.notify_plan(views, clock.parse(now))
            covered = l1.notify_plan(views, clock.parse(now), covered_at=clock.parse("2027-01-11T17:00:00+09:00"))
        self.assertEqual([p["channel"] for p in missed], ["immediate"])
        self.assertNotIn("新しく入りました", missed[0]["line"])
        self.assertEqual(covered, [])

    def test_the_evening_starts_at_the_configured_time(self):
        now = clock.parse("2027-01-12T16:10:00+09:00")
        self.assertEqual(l1.target_date(now, batch_at="16:00").isoformat(), "2027-01-13")
        with StateDir(now.isoformat()):
            views = views_at(tomorrow_meetings(), now.isoformat(), "2027-01-13")
            self.assertEqual(len(l1.notify_plan(views, now, {"batch_at": "16:00"})), 2)
            self.assertEqual(l1.notify_plan(views, now), [])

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
            covered = clock.parse("2027-01-11T17:00:00+09:00")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T13:00:00+09:00"), covered_at=covered), [])
            self.assertEqual(len(l1.notify_plan(views, clock.parse("2027-01-12T15:30:00+09:00"), covered_at=covered)), 1)

    def test_same_day_meeting_known_at_last_evening_batch_is_not_told_again(self):
        known = event("known", "2027-01-12T14:00:00+09:00", "2027-01-12T15:00:00+09:00", people=(OGAWA,),
                      updated_at="2027-01-11T16:59:00+09:00")
        with StateDir():
            views = views_at([known], "2027-01-12T13:00:00+09:00", "2027-01-12")
            self.assertEqual(l1.notify_plan(views, clock.parse("2027-01-12T13:00:00+09:00"),
                                            covered_at=clock.parse("2027-01-11T17:00:00+09:00")), [])

    def test_second_run_in_the_same_state_tells_nothing(self):
        moment = "2027-01-12T17:00:00+09:00"
        with StateDir(moment):
            views = views_at(tomorrow_meetings(), moment, "2027-01-13")
            first = l1.notify_plan(views, clock.parse(moment))
            l1.record_plan(first, open_session=True)
            second = l1.notify_plan(views_at(tomorrow_meetings(), moment, "2027-01-13"), clock.parse(moment))
            self.assertEqual((len(first), second), (2, []))
            self.assertEqual(len(store.read_all("notices")), 2)

    def test_two_sessions_with_one_plan_tell_it_once(self):
        moment = "2027-01-12T17:00:00+09:00"
        with StateDir(moment):
            plan = l1.notify_plan(views_at(tomorrow_meetings(), moment, "2027-01-13"), clock.parse(moment))
            first = l1.record_plan(plan, open_session=True)
            second = l1.record_plan(plan, open_session=True)  # planned before the first one told it
            self.assertEqual(([n["event_id"] for n in first], second), (["calendar:launch", "calendar:sync"], []))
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
