"""Skill selection gives what the job needs and nothing else (principle 2, R-5)."""

import unittest

from deskstack import skills_index


class SkillsIndexTest(unittest.TestCase):
    def test_meeting_prep_gets_exactly_four_skills(self):
        chosen = skills_index.select("expand", ("meeting_prep",))
        self.assertEqual(sorted(chosen),
                         ["meeting-prep", "p1-decider", "p3-numbers", "p4-reversibility"])

    def test_meeting_prep_excludes_request_and_notice_skills(self):
        chosen = skills_index.select("expand", ("meeting_prep",))
        self.assertNotIn("b2-request-letter", chosen)
        self.assertNotIn("b3-decision-notice", chosen)

    def test_plain_dig_gets_no_skill(self):
        self.assertEqual(skills_index.select("dig"), [])

    def test_each_tag_passes_only_its_own_skills(self):
        expected = {"post_meeting": ["post-meeting"], "request_letter": ["b2-request-letter"],
                    "decision_notice": ["b3-decision-notice"], "decider": ["p1-decider"],
                    "decision": ["p1-decider", "p4-reversibility"], "guardrail": ["p2-guardrails"],
                    "goal": ["b1-goal-ops"], "numbers": ["p3-numbers"]}
        for tag, names in expected.items():
            self.assertEqual(skills_index.select("write", (tag,)), names, tag)

    def test_structure_needs_no_tag(self):
        self.assertEqual(skills_index.select("structure"), ["structure"])

    def test_every_skill_has_content(self):
        self.assertEqual([s["name"] for s in skills_index.index() if not s["available"]], [])
