"""Format checks for skills/retro/SKILL.md workflow step numbers."""

from collections import Counter
import re
import unittest

from tests import REPO_ROOT

STEP_HEADING = re.compile(r"^### Step ([^:\s]+):")
EXPECTED_STEPS = ["0a", "0b", "0c", "0d", "1", "2", "3", "4", "5", "6"]


def extract_step_ids(text):
    """Return all '### Step <id>:' identifiers outside fenced code blocks, in document order."""
    step_ids = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced:
            match = STEP_HEADING.match(line)
            if match:
                step_ids.append(match.group(1))
    return step_ids


def duplicate_step_ids(step_ids):
    """Return a dict of step_id -> count for any step_id appearing more than once."""
    return {step_id: count for step_id, count in Counter(step_ids).items() if count > 1}


class RetroFormatTest(unittest.TestCase):
    def test_retro_workflow_step_numbers_are_unique(self):
        text = (REPO_ROOT / "skills/retro/SKILL.md").read_text(encoding="utf-8")
        step_ids = extract_step_ids(text)
        duplicates = duplicate_step_ids(step_ids)
        self.assertEqual(duplicates, {}, f"duplicate step IDs in skills/retro/SKILL.md: {duplicates}")
        self.assertEqual(step_ids, EXPECTED_STEPS)

    def test_duplicate_step_number_is_detected(self):
        sample = "## Workflow\n\n### Step 0: First\n\n### Step 0: Second\n\n### Step 1: Third\n"
        self.assertEqual(duplicate_step_ids(extract_step_ids(sample)), {"0": 2})


if __name__ == "__main__":
    unittest.main()
