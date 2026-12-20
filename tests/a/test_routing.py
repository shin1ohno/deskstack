"""Routing table: GT19 (any heavy condition or unsure -> heavy), GT18 (light retries once)."""

import unittest

from deskstack import contracts, routing

APPROVED = ["claude-opus-5.5", "gemini-4-neon", "gpt-6.2-sol"]
NONE = {"writes_repo": False, "outbound_or_irreversible": False, "deliverables": 1,
        "independent_check": False, "answerable_from_context": False}


def route(work_type="dig", light_failures=0, **facts):
    return routing.route({**NONE, **facts}, work_type, approved=APPROVED,
                         harness_model="claude-sonnet-4-5", light_failures=light_failures)


class RoutingTest(unittest.TestCase):
    def test_each_heavy_condition_alone_goes_heavy(self):  # GT19
        for fact, value, reason in (("writes_repo", True, "writes_repo"),
                                    ("outbound_or_irreversible", True, "outbound_or_irreversible"),
                                    ("deliverables", 2, "deliverables_gt_1"),
                                    ("independent_check", True, "independent_check")):
            with self.subTest(fact=fact):
                decided = route(**{fact: value})
                self.assertEqual(decided["lane"], "heavy")
                self.assertEqual(decided["reasons"], [reason])
                self.assertTrue(decided["acknowledge_first"])

    def test_unsure_goes_heavy(self):  # GT19
        decided = route(unsure=True, answerable_from_context=True)
        self.assertEqual((decided["lane"], decided["reasons"]), ("heavy", ["unsure"]))

    def test_heavy_condition_beats_an_answer_at_hand(self):
        self.assertEqual(route(writes_repo=True, answerable_from_context=True)["lane"], "heavy")

    def test_nothing_heavy_and_answer_at_hand_is_direct(self):
        decided = route(answerable_from_context=True)
        self.assertEqual((decided["lane"], decided["work_type"]), ("direct", "direct"))
        self.assertEqual(decided["model"]["chosen"], "claude-sonnet-4-5")
        self.assertFalse(decided["acknowledge_first"])

    def test_otherwise_light_with_model_and_skills(self):
        decided = route("write")
        self.assertEqual((decided["lane"], decided["reasons"]), ("light", ["light_default"]))
        self.assertEqual(decided["model"]["chosen"], "gemini-4-neon")

    def test_one_light_failure_still_retries_light(self):  # GT18
        self.assertEqual(route(light_failures=1)["lane"], "light")

    def test_second_light_failure_goes_heavy(self):  # GT18
        decided = route(light_failures=2)
        self.assertEqual((decided["lane"], decided["reasons"]), ("heavy", ["retry_exhausted"]))

    def test_develop_always_goes_heavy(self):
        self.assertEqual(route("develop")["lane"], "heavy")

    def test_decision_is_schema_valid(self):
        for decided in (route(), route(writes_repo=True), route(answerable_from_context=True)):
            self.assertEqual(contracts.validate(decided, contracts.load_schema("route")), [])

    def test_unknown_work_type_is_rejected(self):
        with self.assertRaises(ValueError):
            route("chat")
