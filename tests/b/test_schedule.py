"""When a loop is due: its time has passed and no run that started since then succeeded."""

import unittest

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import clock
from deskstack.loops import schedule

# 2027-01-12 is a Tuesday, 2027-01-15 a Friday and 2027-01-18 a Monday.
EVENING = {"at": ["17:00"]}
HALF_HOURLY = {"every_minutes": 30}


def at(day, time):
    return clock.parse(f"2027-01-{day:02d}T{time}:00+09:00")


ADDED = at(4, "09:00")


def due(table, now, added=ADDED, succeeded=None, failed=(), **more):
    return schedule.due(table, now, added, succeeded, failed, **more)


class DueTest(unittest.TestCase):
    def test_a_loop_is_not_due_before_its_time_and_is_due_from_then_on(self):
        done_yesterday = at(11, "17:00")
        self.assertIsNone(due(EVENING, at(12, "16:59"), succeeded=done_yesterday))
        self.assertEqual(due(EVENING, at(12, "17:00"), succeeded=done_yesterday), at(12, "17:00"))

    def test_a_late_check_still_finds_the_run(self):
        self.assertEqual(due(EVENING, at(12, "22:40"), succeeded=at(11, "17:00")), at(12, "17:00"))

    def test_a_success_ends_it_until_the_next_time(self):
        self.assertIsNone(due(EVENING, at(12, "17:10"), succeeded=at(12, "17:00")))
        self.assertIsNone(due(EVENING, at(13, "16:59"), succeeded=at(12, "17:00")))
        self.assertEqual(due(EVENING, at(13, "17:00"), succeeded=at(12, "17:00")), at(13, "17:00"))

    def test_a_success_that_started_before_the_time_does_not_count_for_it(self):
        self.assertEqual(due(EVENING, at(12, "17:05"), succeeded=at(12, "16:58")), at(12, "17:00"))

    def test_missed_runs_become_one(self):
        # Nothing ran from Tuesday to Thursday. One run on Thursday night settles all of them.
        self.assertEqual(due(EVENING, at(14, "20:00"), succeeded=at(11, "17:00")), at(14, "17:00"))
        self.assertIsNone(due(EVENING, at(14, "20:10"), succeeded=at(14, "20:00")))

    def test_a_missed_friday_run_is_still_due_on_monday_morning(self):
        self.assertEqual(due(EVENING, at(18, "08:00"), succeeded=at(14, "17:00")), at(15, "17:00"))

    def test_nothing_new_is_due_on_a_weekend(self):
        done_friday = at(15, "17:00")
        self.assertIsNone(due(EVENING, at(16, "17:30"), succeeded=done_friday))
        self.assertIsNone(due(HALF_HOURLY, at(17, "11:00"), succeeded=at(15, "18:30")))
        self.assertEqual(due(HALF_HOURLY, at(18, "09:00"), succeeded=at(15, "18:30")), at(18, "09:00"))

    def test_weekdays_can_name_a_weekend(self):
        saturday = {"at": ["10:00"], "weekdays": ["sat"]}
        self.assertEqual(due(saturday, at(16, "10:05")), at(16, "10:00"))
        self.assertIsNone(due(saturday, at(18, "10:05"), succeeded=at(16, "10:05")))

    def test_repeats_stay_inside_working_hours(self):
        self.assertIsNone(due(HALF_HOURLY, at(12, "08:59"), succeeded=at(11, "18:30")))
        self.assertEqual(due(HALF_HOURLY, at(12, "09:00"), succeeded=at(11, "18:30")), at(12, "09:00"))
        self.assertIsNone(due(HALF_HOURLY, at(12, "23:00"), succeeded=at(12, "18:30")))

    def test_two_rules_at_one_time_give_one_run(self):
        both = {"every_minutes": 30, "at": ["17:00"]}
        self.assertEqual(due(both, at(12, "17:00"), succeeded=at(12, "16:30")), at(12, "17:00"))
        self.assertIsNone(due(both, at(12, "17:10"), succeeded=at(12, "17:00")))

    def test_a_loop_added_later_does_not_catch_up_on_earlier_times(self):
        self.assertIsNone(due(EVENING, at(12, "18:00"), added=at(12, "17:30")))
        self.assertEqual(due(EVENING, at(13, "17:00"), added=at(12, "17:30")), at(13, "17:00"))
        self.assertIsNone(due(EVENING, at(13, "17:00"), added=None))

    def test_a_failed_run_is_due_again_after_a_pause(self):
        self.assertIsNone(due(EVENING, at(12, "17:29"), failed=[at(12, "17:00")]))
        self.assertEqual(due(EVENING, at(12, "17:30"), failed=[at(12, "17:00")]), at(12, "17:00"))

    def test_each_further_failure_doubles_the_pause(self):
        twice = [at(12, "17:30"), at(12, "17:00")]
        self.assertIsNone(due(EVENING, at(12, "18:29"), failed=twice))
        self.assertEqual(due(EVENING, at(12, "18:30"), failed=twice), at(12, "17:00"))

    def test_failures_before_the_time_do_not_lengthen_the_pause(self):
        failed = [at(13, "17:00"), at(12, "18:30"), at(12, "17:30"), at(12, "17:00")]
        self.assertEqual(due(EVENING, at(13, "17:30"), failed=failed), at(13, "17:00"))

    def test_the_pause_after_a_failure_does_not_delay_the_next_time(self):
        self.assertEqual(due(EVENING, at(12, "17:00"), failed=[at(12, "16:50")]), at(12, "17:00"))

    def test_from_the_third_failure_of_a_day_the_pause_goes_on_over_the_next_times(self):
        failed = [at(12, "10:00"), at(12, "09:30"), at(12, "09:00")]
        self.assertIsNone(due(HALF_HOURLY, at(12, "11:59"), failed=failed))
        self.assertEqual(due(HALF_HOURLY, at(12, "12:00"), failed=failed), at(12, "12:00"))
        self.assertEqual(due(HALF_HOURLY, at(12, "10:00"), failed=failed[1:]), at(12, "10:00"))

    def test_a_success_and_a_new_start_on_the_timetable_end_the_count_of_a_day(self):
        failed = [at(12, "10:00"), at(12, "09:30"), at(12, "09:00")]
        self.assertEqual(due(HALF_HOURLY, at(12, "10:30"), succeeded=at(12, "09:40"), failed=failed), at(12, "10:30"))
        self.assertEqual(due(HALF_HOURLY, at(12, "10:30"), added=at(12, "10:10"), failed=failed), at(12, "10:30"))

    def test_the_pause_of_a_broken_loop_grows_no_longer_than_two_hours(self):
        failed = [at(12, time) for time in ("14:00", "12:00", "10:00", "09:30", "09:00")]
        self.assertIsNone(due(HALF_HOURLY, at(12, "15:59"), failed=failed))
        self.assertEqual(due(HALF_HOURLY, at(12, "16:00"), failed=failed), at(12, "16:00"))

    def test_a_fixed_time_gets_one_try_during_the_pause_also_when_the_check_comes_late(self):
        both = {"every_minutes": 30, "at": ["17:00"]}
        failed = [at(12, time) for time in ("16:00", "10:00", "09:30", "09:00")]
        self.assertIsNone(due(both, at(12, "16:59"), failed=failed))
        for time in ("17:00", "17:40"):
            self.assertIsNotNone(due(both, at(12, time), failed=failed), time)
        self.assertIsNone(due(both, at(12, "18:59"), failed=[at(12, "17:00"), *failed]))

    def test_the_first_time_of_a_day_gets_a_try_whatever_failed_in_the_night(self):
        failed = [at(13, time) for time in ("08:50", "08:00", "02:30", "00:30")]
        self.assertEqual(due(HALF_HOURLY, at(13, "09:00"), failed=failed), at(13, "09:00"))
        self.assertEqual(due(HALF_HOURLY, at(13, "09:30"), failed=[at(13, "09:00"), *failed]), at(13, "09:30"))

    def test_runs_by_hand_do_not_make_a_loop_broken(self):
        by_hand = [at(12, "09:20"), at(12, "09:10")]
        failed = [*by_hand, at(12, "09:00")]
        self.assertIsNone(due(HALF_HOURLY, at(12, "10:00"), failed=[at(12, "09:30"), *failed]))
        self.assertEqual(due(HALF_HOURLY, at(12, "10:00"), failed=[at(12, "09:30"), *failed], by_hand=by_hand),
                         at(12, "10:00"))


class NextTest(unittest.TestCase):
    def test_the_next_time_skips_the_weekend(self):
        self.assertEqual(schedule.following(EVENING, at(15, "17:00")), at(18, "17:00"))
        self.assertEqual(schedule.following(HALF_HOURLY, at(12, "10:10")), at(12, "10:30"))


class TimetableTest(unittest.TestCase):
    def test_an_entry_without_a_schedule_uses_its_interval_and_batch_time(self):
        self.assertEqual(schedule.timetable({"loop": "L1", "interval_minutes": 30, "batch_at": "17:00"}),
                         {"every_minutes": 30, "at": ["17:00"]})
        self.assertEqual(schedule.timetable({"loop": "L4", "interval_minutes": 60}), {"every_minutes": 60})

    def test_a_schedule_replaces_the_interval_and_the_batch_time(self):
        entry = {"loop": "L1", "interval_minutes": 30, "batch_at": "17:00", "schedule": EVENING}
        self.assertEqual(schedule.timetable(entry), EVENING)

    def test_a_rule_that_cannot_be_followed_is_refused_not_ignored(self):
        entry = {"loop": "L5", "interval_minutes": 60,
                 "schedule": {"after_event": {"event": "meeting_end", "minutes": [10]}}}
        with self.assertRaises(schedule.Unsupported):
            schedule.timetable(entry)


if __name__ == "__main__":
    unittest.main()
