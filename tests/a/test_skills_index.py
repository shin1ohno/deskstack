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

    def test_only_meeting_prep_has_content_in_v1(self):
        available = [s["name"] for s in skills_index.index() if s["available"]]
        self.assertEqual(available, ["meeting-prep"])
