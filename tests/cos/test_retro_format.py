"""The parts that the /retro skill and the session-retrospective agent must have.

Both came from the setup repository unchanged. test_plugin_format.py checks their front matter.
"""

from collections import Counter
import re
import unittest

from tests import REPO_ROOT
from tests.cos.front_matter import front_matter, headings

AGENT = "session-retrospective"
STEP_HEADING = re.compile(r"^### Step ([^:\s]+):")
SKILL_SECTIONS = (
    "## Workflow",
    "### Step 0a: Summarize Session Context",
    "### Step 0b: Collect Session Metrics",
    "### Step 0c: Recall Past Retro Records",
    "### Step 0d: Sweep Deflected / Dropped Review Findings",
    "### Step 1: Launch Retrospective Agent",
    "### Step 2: Persist the Full Retrospective to Memory",
    "### Step 3: Present Findings",
    "### Step 4: User Selection",
    "### Step 5: Implement",
    "### Step 6: Write Back Adoption Decisions",
)
EXPECTED_STEPS = ["0a", "0b", "0c", "0d", "1", "2", "3", "4", "5", "6"]
AGENT_SECTIONS = ("## Expected Input", "## Deduplication Guard", "## Output Format", "## Baseline discipline")


def body(text):
    """The lines after the front matter, or all lines without one."""
    lines = text.splitlines()
    parsed = front_matter(lines)
    return lines[parsed[1] + 1:] if parsed else lines


def missing_sections(text, sections):
    present = headings(body(text))
    return [section for section in sections if section not in present]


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
    def setUp(self):
        self.skill = (REPO_ROOT / "skills/retro/SKILL.md").read_text(encoding="utf-8")
        self.agent = (REPO_ROOT / f"agents/{AGENT}.md").read_text(encoding="utf-8")

    def test_retro_workflow_step_numbers_are_unique(self):
        text = (REPO_ROOT / "skills/retro/SKILL.md").read_text(encoding="utf-8")
        step_ids = extract_step_ids(text)
        duplicates = duplicate_step_ids(step_ids)
        self.assertEqual(duplicates, {}, f"duplicate step IDs in skills/retro/SKILL.md: {duplicates}")
        self.assertEqual(step_ids, EXPECTED_STEPS)

    def test_duplicate_step_number_is_detected(self):
        sample = "## Workflow\n\n### Step 0: First\n\n### Step 0: Second\n\n### Step 1: Third\n"
        self.assertEqual(duplicate_step_ids(extract_step_ids(sample)), {"0": 2})

    def test_the_skill_has_its_sections(self):
        self.assertEqual(missing_sections(self.skill, SKILL_SECTIONS), [])

    def test_the_agent_has_its_sections(self):
        self.assertEqual(missing_sections(self.agent, AGENT_SECTIONS), [])

    def test_the_skill_names_the_agent_it_launches(self):
        self.assertTrue(any(AGENT in line for line in body(self.skill)))

    def test_a_missing_section_is_reported(self):
        sample = "---\nname: x\n---\n### Step 0: First\n```\n### Step 1: In a code block\n```\n"
        self.assertEqual(missing_sections(sample, ["### Step 0: First", "### Step 1: In a code block"]),
                         ["### Step 1: In a code block"])


if __name__ == "__main__":
    unittest.main()
