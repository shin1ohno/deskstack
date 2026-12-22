"""The work-type skills exist as the index says, and the secretary's steps pass and record them."""

import json
import os
import re
import shlex
import subprocess
import sys
import unittest

from tests import REPO_ROOT
from tests.a import HomeTestCase
from deskstack import clock, decisions, ledger, skills_index, worker_brief

SKILLS = REPO_ROOT / "skills"
SECRETARY = SKILLS / "secretary" / "SKILL.md"
ROW = re.compile(r"^\s*\| [^|]+ \| `--(tag|work-type) (\w+)`[^|]* \| ([^|]+) \|$", re.M)
LINK = re.compile(r"`(\.\./[\w./-]+\.md)`")
WIDE = re.compile(r"[^\x00-\x7f]")


def estimated_tokens(text: str) -> int:
    """Within 7% of the measured size of nine skills: 2.7 ASCII or 0.94 other characters per token."""
    wide = len(WIDE.findall(text))
    return round((len(text) - wide) / 2.7 + wide / 0.94)


def table() -> dict[tuple[str, str], list[str]]:
    """The secretary's table: ("tag" or "work-type", value) -> the skills it says the worker gets."""
    return {(kind, value): re.findall(r"`([\w-]+)`", skills)
            for kind, value, skills in ROW.findall(SECRETARY.read_text("utf-8"))}


class SkillFilesTest(unittest.TestCase):
    def test_available_means_a_skill_file_with_its_own_name_and_a_description(self):
        for entry in skills_index.index():
            path = SKILLS / entry["name"] / "SKILL.md"
            self.assertEqual(entry["available"], path.is_file(), entry["name"])
            head = path.read_text("utf-8").split("---")[1]
            self.assertIn(f"\nname: {entry['name']}\n", head)
            self.assertRegex(head, r"\ndescription: \S")

    def test_links_to_other_files_resolve(self):
        for entry in skills_index.index():
            folder = SKILLS / entry["name"]
            for link in LINK.findall((folder / "SKILL.md").read_text("utf-8")):
                self.assertTrue((folder / link).is_file(), f"{entry['name']}: {link}")

    def test_index_tokens_follow_the_size_of_the_file(self):
        for entry in skills_index.index():
            size = estimated_tokens((SKILLS / entry["name"] / "SKILL.md").read_text("utf-8"))
            self.assertLess(abs(entry["tokens"] - size) / size, 0.15, f"{entry['name']}: about {size}")


class SecretaryTableTest(HomeTestCase):
    def test_each_row_passes_exactly_the_skills_it_names(self):
        self.assertEqual(len(table()), 10)
        for (kind, value), named in table().items():
            chosen = skills_index.select("write", (value,)) if kind == "tag" else skills_index.select(value)
            self.assertEqual(sorted(chosen), sorted(named), value)

    def test_every_index_condition_has_a_row(self):
        used = {condition for entry in skills_index.index() for condition in entry["use_for"]}
        rows = {("type:" if kind == "work-type" else "tag:") + value for kind, value in table()}
        self.assertEqual(rows, used)

    def test_no_brief_calls_a_skill_empty(self):
        for kind, value in table():
            request = {"goal": "g", "success": ["s"], "acceptance": ["a"],
                       "work_type": value if kind == "work-type" else "write",
                       "tags": [value] if kind == "tag" else []}
            self.assertNotIn("まだ中身のないスキル", worker_brief.build(request))


class SecretaryCommandsTest(HomeTestCase):
    """The commands of steps 6 and 7, run as the skill writes them."""

    def deskstack(self, line: str, **values: str) -> None:
        argv = []
        for part in shlex.split(line)[1:]:
            for name, value in values.items():
                part = part.replace(name, value)
            argv.append(part)
        self.assertFalse([p for p in argv if re.search(r"<[^>]+>", p)], argv)
        done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "deskstack"), *argv],
                              capture_output=True, text=True, env=dict(os.environ), timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_provisional_skill_gets_one_waiting_decision_with_the_three_choices(self):
        text = SECRETARY.read_text("utf-8")
        provisional = [e["name"] for e in skills_index.index() if e.get("provisional")]
        self.assertEqual(provisional, ["p2-guardrails", "b1-goal-ops"])
        line = next(l for l in text.splitlines() if l.startswith("deskstack ledger open"))
        due = "2027-01-26T10:00:00+09:00"
        self.deskstack(line, **{"<型の名前>": "p2-guardrails", "<初めて渡した日の14日後>": due})
        item = ledger.list_items(kind="decision_pending")[0]
        self.assertEqual((item["state"], item["due"]), ("waiting", due))
        self.assertEqual((clock.parse(item["due"]) - clock.now()).days, 14)
        self.assertEqual([o["label"][:2] for o in item["options"]], ["確定", "修正", "削除", "暫定"])

    def test_a_correction_is_kept_under_the_name_of_the_skill(self):
        command = re.search(r"`(deskstack decide record --kind correction [^`]+)`", SECRETARY.read_text("utf-8"))[1]
        self.deskstack(command, **{"<型の名前>": "p1-decider", "<直した点>": "立場を直した",
                                   "<この型だけ | 全体の原則>": "この型だけ", "<理由>": "推奨の立場だった",
                                   "<どの会話か>": "conv-1"})
        line = decisions.entries()[-1]
        self.assertEqual((line["kind"], line["category"]), ("correction", "p1-decider"))


if __name__ == "__main__":
    unittest.main()
