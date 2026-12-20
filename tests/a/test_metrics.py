"""Weekly metrics: values equal a hand count over a small journal."""

from datetime import timedelta

from tests.a import HomeTestCase
from deskstack import clock, journal, metrics, questions

T0 = "2027-01-11T10:00:00+09:00"


def line(lane, secs=10, ack=None, **fields):
    entry = {"v": 1, "at": T0, "origin": "user", "lane": lane, "received_at": T0,
             "returned_at": clock.stamp(clock.parse(T0) + timedelta(seconds=secs))}
    if ack is not None:
        entry["acknowledged_at"] = clock.stamp(clock.parse(T0) + timedelta(seconds=ack))
    entry.update(fields)
    return entry


GOOD_Q = {"options": 3, "has_keep": True, "has_recommendation": True, "owner_only": True}
BAD_Q = {"options": 1, "has_keep": False, "has_recommendation": False, "owner_only": False}

JOURNAL = [
    line("direct", 20, question=GOOD_Q),                                   # fast direct
    line("direct", 45, question=BAD_Q),                                    # slow direct
    line("light", 200, work_type="dig", model="claude-opus-5.5", model_first_choice="gpt-6.2-sol",
         fallback_reason="not approved", tokens_loaded=1000,
         skills_given=["p3-numbers"], skills_used=[{"skill": "p3-numbers", "used": False}]),
    line("light", 400, work_type="dig", retries=2, escalated=True, tokens_loaded=3000,
         model="gpt-6.2-sol", model_first_choice="gpt-6.2-sol"),
    line("heavy", 900, ack=10, stopped=[{"guardrail": "G1", "level": "draft"}]),
    line("heavy", 900, ack=60, unhandled_reason="情報源がない", model="claude-opus-5.5",
         model_first_choice="gpt-6.2-sol",
         skills_used=[{"skill": "structure", "used": True}]),
]


class MetricsTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.values = metrics.compute(JOURNAL)

    def test_question_metrics(self):
        self.assertEqual(self.values["M-s1"]["value"], 0.5)   # 1 of 2 questions owner-only
        self.assertEqual(self.values["M-s2"]["value"], 0.5)   # 1 of 2 complete

    def test_waiting_metric_by_lane(self):
        # fast: direct 20s, light 200s, heavy ack 10s -> 3 of 6
        self.assertEqual(self.values["M-s8"]["value"], 0.5)
        self.assertEqual(self.values["M-s8"]["by_lane"], {"direct": 0.5, "light": 0.5, "heavy": 0.5})

    def test_counts(self):
        self.assertEqual(self.values["M-s6"]["value"], 1)
        self.assertEqual(self.values["M-g"]["by_guardrail"], {"G1": 1})
        self.assertEqual(self.values["M-p23"]["value"], 1)
        self.assertEqual(self.values["M-p4"]["value"], 0.25)  # 1 escalated of 4 light+heavy
        self.assertEqual(self.values["M-p2"]["value"], {"dig": 2000})

    def test_skill_and_model_metrics(self):
        self.assertEqual(self.values["M-p27"]["given_unused"], {"p3-numbers": 1})
        self.assertEqual(self.values["M-p27"]["used_not_given"], {"structure": 1})
        self.assertEqual(self.values["M-p35"]["value"], round(2 / 3, 3))
        self.assertEqual(self.values["M-p35"]["missing_reason"], 1)

    def test_weekly_sheet_from_the_journal_file(self):
        for entry in JOURNAL:
            journal.end({k: v for k, v in entry.items() if k not in ("lane", "at")}, lane=entry["lane"])
        sheet = metrics.weekly(clock.parse("2027-01-12T10:00:00+09:00"))
        self.assertEqual(sheet["journal_lines"], 6)
        self.assertIn("M-s1", sheet["broken"])
        broken = next(r for r in sheet["metrics"] if r["id"] == "M-s1")
        self.assertEqual(questions.validate(broken["question"]["options"]), [])
        self.assertIn("M-p35", sheet["broken"])
        self.assertIn("| M-s8", metrics.render_markdown(sheet))

    def test_lines_outside_the_window_are_left_out(self):
        sheet = metrics.weekly(clock.parse("2027-01-30T10:00:00+09:00"), lines=JOURNAL)
        self.assertEqual(sheet["journal_lines"], 0)
        self.assertEqual(sheet["broken"], [])

    def test_empty_journal_judges_nothing(self):
        sheet = metrics.weekly(lines=[])
        self.assertTrue(all(r["passed"] is None for r in sheet["metrics"]))
