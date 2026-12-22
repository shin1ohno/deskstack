"""Three examples per work type route to the expected skills, and the comparison counts correctly."""

import importlib.util
import json
import unittest

from tests import REPO_ROOT
from deskstack import routing, skills_index

FOLDER = REPO_ROOT / "evals" / "worktypes"
FACTS = {"writes_repo": False, "outbound_or_irreversible": False, "deliverables": 1,
         "independent_check": False, "answerable_from_context": False}
spec = importlib.util.spec_from_file_location("worktype_compare", FOLDER / "compare.py")
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)


def by_skill() -> dict[str, list[dict]]:
    return {d["skill"]: d["examples"] for d in (json.loads(p.read_text("utf-8")) for p in FOLDER.glob("*.json"))}


class ExamplesTest(unittest.TestCase):
    def test_every_work_type_has_one_example_of_each_kind(self):
        found = by_skill()
        self.assertEqual(set(found), {s["name"] for s in skills_index.index()} - {"meeting-prep"})
        for skill, examples in found.items():
            self.assertEqual([e["kind"] for e in examples], ["match", "incomplete", "no_match"], skill)

    def test_each_example_passes_exactly_the_expected_skills(self):
        for skill, examples in by_skill().items():
            for example in examples:
                with self.subTest(skill=skill, kind=example["kind"]):
                    decided = routing.route(FACTS, example["work_type"], approved=[], harness_model="m",
                                            tags=tuple(example["tags"]))
                    self.assertEqual(decided["lane"], "light")
                    self.assertEqual(sorted(decided["skills"]), sorted(example["skills"]))
                    self.assertEqual(skill in decided["skills"], example["kind"] != "no_match")

    def test_examples_that_are_compared_have_rules(self):
        for skill, examples in by_skill().items():
            for example in examples:
                self.assertEqual(bool(example.get("rules")), example["kind"] != "no_match", skill)


class ComparisonTest(unittest.TestCase):
    def cell(self, with_kept, without_kept):
        return {"skill": "s", "outputs": [{"arm": "with", "trial": 1, "kept": with_kept},
                                          {"arm": "without", "trial": 1, "kept": without_kept}]}

    def test_a_clear_gain_is_a_difference_and_a_small_one_is_not(self):
        clear = compare.summarize([self.cell([True] * 10, [True] * 5 + [False] * 5)])[0]
        small = compare.summarize([self.cell([True] * 10, [True] * 9 + [False])])[0]
        self.assertEqual((clear["with"], clear["without"], clear["difference"]), (1.0, 0.5, True))
        self.assertFalse(small["difference"])

    def test_only_the_with_arm_gets_the_skill_and_the_files_it_links_to(self):
        marks = ["# After the meeting", "# Request letter", "# Decision notice"]
        given, bare = compare.system_prompt(["post-meeting"]), compare.system_prompt([])
        self.assertTrue(all(mark in given for mark in marks))
        self.assertFalse(any(mark in bare for mark in marks))
        self.assertIn("worker の共通ルール", bare)


if __name__ == "__main__":
    unittest.main()
