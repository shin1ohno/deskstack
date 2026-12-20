"""GT17: only approved models; review uses another vendor; a fallback says why."""

import unittest

from deskstack import models

ALL = ["gpt-6.2-sol", "gpt-6.2-astra", "gemini-4-neon", "claude-opus-5.5", "claude-fable-5.2"]
CLAUDE_ONLY = ["claude-opus-5.5", "claude-fable-5.2"]
TYPES = ("dig", "write", "expand", "structure", "review")


class ModelsTest(unittest.TestCase):
    def test_claude_only_environment_never_gets_another_vendor(self):  # GT17
        for work_type in TYPES:
            with self.subTest(work_type=work_type):
                chosen = models.choose(work_type, CLAUDE_ONLY, "claude-sonnet-4-5")["chosen"]
                self.assertIn(chosen, CLAUDE_ONLY + ["claude-sonnet-4-5"])

    def test_first_choice_is_used_when_approved(self):
        self.assertEqual(models.choose("dig", ALL, "h"),
                         {"chosen": "gpt-6.2-sol", "first_choice": "gpt-6.2-sol"})

    def test_fallback_names_the_first_choice_and_the_reason(self):
        picked = models.choose("dig", CLAUDE_ONLY, "h")
        self.assertEqual(picked, {"chosen": "claude-opus-5.5", "first_choice": "gpt-6.2-sol",
                                  "fallback_reason": "not_approved"})

    def test_no_approved_candidate_uses_the_harness_model(self):  # GT17
        picked = models.choose("structure", [], "claude-sonnet-4-5")
        self.assertEqual(picked["chosen"], "claude-sonnet-4-5")
        self.assertEqual(picked["fallback_reason"], "harness_default")

    def test_review_uses_another_vendor_than_the_producer(self):
        picked = models.choose("review", ALL, "h", producer_model="gpt-6.2-sol")
        self.assertNotEqual(models.vendor(picked["chosen"]), "openai")
        picked = models.choose("review", ALL, "h", producer_model="claude-opus-5.5")
        self.assertNotEqual(models.vendor(picked["chosen"]), "anthropic")

    def test_review_falls_back_to_same_vendor_other_model(self):
        picked = models.choose("review", CLAUDE_ONLY, "h", producer_model="claude-opus-5.5")
        self.assertEqual(picked["chosen"], "claude-fable-5.2")
