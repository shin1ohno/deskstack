"""The secretary skill text, the journal schema and the fake controller tool agree.

An agent follows the `deskstack journal end` examples in skills/secretary/SKILL.md.
Each example, run as written through bin/deskstack, must append one journal line
without a schema error; the heavy example takes its `cos_task_id` from what the
fake controller tool returns. The schema itself stays strict: the free-text
shapes the agent-tier run tried (R-1, G4-1) are still refused.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from tests import REPO_ROOT
from tests.a import HomeTestCase
from deskstack import contracts, fake_mcp, journal, store

SKILL = REPO_ROOT / "skills" / "secretary" / "SKILL.md"
DESKSTACK = REPO_ROOT / "bin" / "deskstack"
ENTRY = "<begin の出力>"
TASK_ID = "<controller が返した task_id>"
TAB = "<controller が返した tab>"


def skill_examples() -> dict:
    """lane -> argv of each `deskstack journal end` example line in the skill text."""
    examples = {}
    for line in SKILL.read_text("utf-8").splitlines():
        if line.startswith("deskstack journal end "):
            argv = shlex.split(line)
            examples[argv[argv.index("--lane") + 1]] = argv
    return examples


def fork_pattern() -> str:
    schema = json.loads((REPO_ROOT / "contracts" / "schemas" / "journal.schema.json").read_text("utf-8"))
    return schema["properties"]["fork"]["properties"]["cos_task_id"]["pattern"]


class SkillJournalExamplesTest(HomeTestCase):
    def deskstack(self, argv):
        return subprocess.run([sys.executable, str(DESKSTACK), *argv], capture_output=True, text=True,
                              env=dict(os.environ), timeout=30)

    def controller_reply(self) -> dict:
        is_error, reply = fake_mcp.run_tool("cos_start_controller", {"brief": "rq-06 develop"})
        self.assertFalse(is_error)
        return reply

    def test_the_skill_shows_one_example_per_lane(self):
        self.assertEqual(sorted(skill_examples()), ["direct", "heavy", "light"])

    def test_each_example_appends_one_line_without_a_schema_error(self):
        reply = self.controller_reply()
        for lane, argv in sorted(skill_examples().items()):
            with self.subTest(lane=lane):
                begun = self.deskstack(["journal", "begin", "--origin", "user", "--subject", f"rq {lane}"])
                self.assertEqual(begun.returncode, 0, begun.stderr)
                filled = [begun.stdout.strip() if part == ENTRY else
                          part.replace(TASK_ID, reply["task_id"]).replace(TAB, reply["tab"])
                          for part in argv[1:]]
                self.assertFalse([p for p in filled if "<" in p and ">" in p], "a placeholder is left")
                ended = self.deskstack(filled)
                self.assertEqual(ended.returncode, 0, ended.stderr)
                self.assertEqual(store.read_all("journal")[-1]["lane"], lane)
        heavy = store.read_all("journal")[[l["lane"] for l in store.read_all("journal")].index("heavy")]
        self.assertEqual(heavy["fork"]["cos_task_id"], reply["task_id"])
        self.assertEqual(len(store.read_all("journal")), 3)

    def test_the_controller_returns_a_task_id_in_the_schema_form(self):
        first, second = self.controller_reply(), self.controller_reply()
        self.assertRegex(first["task_id"], fork_pattern())
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.assertTrue(first["tab"])


class JournalSchemaStaysStrictTest(HomeTestCase):
    """The shapes the agent-tier sessions tried are still refused; nothing is written."""

    def refused(self, **fields):
        with self.assertRaises(contracts.SchemaError):
            journal.end(journal.begin("user", subject="rq"), lane="heavy", **fields)
        self.assertEqual(store.read_all("journal"), [])

    def test_free_text_stopped_operation_is_refused(self):
        self.refused(stopped=["PR の公開"])

    def test_tab_name_as_task_id_is_refused(self):
        self.refused(fork={"cos_task_id": "cos-7a6e", "tab": "cos-7a6e", "next_return": "PR 下書き"})

    def test_unknown_fields_are_refused(self):
        self.refused(skills=[])
        self.refused(note="未実行")

    def test_schema_pattern_is_sixteen_hex(self):
        self.assertTrue(re.fullmatch(fork_pattern(), "0123456789abcdef"))
        self.assertFalse(re.fullmatch(fork_pattern(), "cos-7a6e"))
