"""GT20: a question offers 2-3 options, keep-as-is, exactly one recommendation and costs."""

import unittest

from tests.a import options
from deskstack import questions


class QuestionsTest(unittest.TestCase):
    def test_two_options_keep_and_one_recommendation_pass(self):
        self.assertEqual(questions.validate(options()), [])
        self.assertEqual(questions.validate(options(keys=("A", "B", "C", "keep"))), [])

    def test_single_option_is_rejected(self):
        self.assertTrue(questions.validate(options(keys=("A", "keep"))))

    def test_missing_keep_is_rejected(self):
        self.assertTrue(questions.validate(options(keys=("A", "B", "C"))))

    def test_no_recommendation_is_rejected(self):
        self.assertTrue(questions.validate(options(recommended=None)))

    def test_two_recommendations_are_rejected(self):
        opts = options()
        opts[1]["recommended"] = True
        self.assertTrue(questions.validate(opts))

    def test_option_without_cost_is_rejected(self):
        opts = options()
        opts[0]["cost"] = ""
        self.assertTrue(questions.validate(opts))

    def test_summary_counts_the_shape(self):
        self.assertEqual(questions.summary(options()),
                         {"options": 3, "has_keep": True, "has_recommendation": True})


if __name__ == "__main__":
    unittest.main()
