"""The secretary skill text, the journal schema and the fake controller tool agree.

An agent follows the `deskstack journal end` examples in skills/secretary/SKILL.md.
Each example, run as written through bin/deskstack, must append one journal line
without a schema error; the heavy example takes its `cos_task_id` from what the
fake controller tool returns. The schema itself stays strict: the free-text
shapes the agent-tier run tried (R-1, G4-1) are still refused.

`--route` copies the routing decision into the line, so the weekly metrics have
what they read also when the skill text is followed to the letter (SL-6).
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
from deskstack import clock, contracts, fake_mcp, journal, metrics, skills_index, store

SKILL = REPO_ROOT / "skills" / "secretary" / "SKILL.md"
DESKSTACK = REPO_ROOT / "bin" / "deskstack"
ENTRY = "<begin の出力>"
ROUTE = "<route の出力>"
FACTS = {"writes_repo": False, "outbound_or_irreversible": False, "deliverables": 1,
         "independent_check": False, "answerable_from_context": False}
# lane -> arguments of `deskstack route` that end in that lane
ROUTES = {
    "direct": ["--work-type", "direct", "--facts", json.dumps({**FACTS, "answerable_from_context": True})],
    "light": ["--work-type", "structure", "--facts", json.dumps(FACTS)],
    "heavy": ["--work-type", "develop", "--facts", json.dumps({**FACTS, "writes_repo": True})],
}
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


class CliCase(HomeTestCase):
    def deskstack(self, argv):
        return subprocess.run([sys.executable, str(DESKSTACK), *argv], capture_output=True, text=True,
                              env=dict(os.environ), timeout=30)

    def output(self, *argv) -> str:
        done = self.deskstack(argv)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()


class SkillJournalExamplesTest(CliCase):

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
                route = self.output("route", *ROUTES[lane])
                filled = [begun.stdout.strip() if part == ENTRY else route if part == ROUTE else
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


class RouteInTheJournalTest(CliCase):
    """`journal end --route` on an install with no approved model, the default."""

    def end(self, route, lane, **fields):
        entry = self.output("journal", "begin", "--origin", "user", "--subject", "rq")
        return self.deskstack(["journal", "end", "--entry", entry, "--lane", lane, "--route", route,
                               "--json", json.dumps(fields)])

    def metric(self, metric_id):
        sheet = metrics.weekly(clock.parse("2027-01-12T10:00:01+09:00"))
        return next(row for row in sheet["metrics"] if row["id"] == metric_id)

    def test_a_light_request_records_the_model_the_reason_and_the_tokens(self):
        self.assertEqual(self.end(self.output("route", *ROUTES["light"]), "light").returncode, 0)
        [line] = store.read_all("journal")
        self.assertEqual({k: line.get(k) for k in ("work_type", "model", "model_first_choice", "fallback_reason",
                                                   "skills_given", "tokens_loaded", "escalated")},
                         {"work_type": "structure", "model": "harness", "model_first_choice": "claude-fable-5.2",
                          "fallback_reason": "harness_default", "skills_given": ["structure"],
                          "tokens_loaded": skills_index.entry("structure")["tokens"], "escalated": None})
        self.assertIs(self.metric("M-p35")["passed"], True)
        self.assertEqual(self.metric("M-p2")["value"], {"structure": line["tokens_loaded"]})

    def test_a_request_that_failed_twice_in_the_light_lane_counts_as_escalated(self):
        route = self.output("route", *ROUTES["light"], "--light-failures", "2")
        self.assertEqual(self.end(route, "heavy").returncode, 0)
        self.assertEqual(self.end(self.output("route", *ROUTES["light"]), "light", retries=1).returncode, 0)
        self.assertEqual((self.metric("M-p4")["value"], self.metric("M-p4")["mean_retries"]), (0.5, 0.5))

    def test_another_model_than_the_routed_one_needs_a_reason_of_its_own(self):
        route = self.output("route", *ROUTES["light"])
        self.assertEqual(self.end(route, "light", model="claude-opus-5.5").returncode, 0)
        self.assertEqual(self.metric("M-p35")["missing_reason"], 1)
        self.assertEqual(self.end(route, "light", model="claude-opus-5.5",
                                  fallback_reason="not_available").returncode, 0)
        self.assertEqual(self.metric("M-p35")["missing_reason"], 1)

    def test_a_route_that_is_not_the_one_of_the_lane_writes_nothing(self):
        for route, lane in ((self.output("route", *ROUTES["light"]), "heavy"), ('{"lane": "light"}', "light"),
                            ("[]", "light")):
            with self.subTest(route=route[:20], lane=lane):
                self.assertEqual(self.end(route, lane).returncode, 1)
        self.assertEqual(store.read_all("journal"), [])

    def test_the_skill_lets_the_secretary_record_what_the_route_cannot_know(self):
        text = SKILL.read_text("utf-8")
        listed = set(re.findall(r"^ {3}- `(\w+)`", text[text.index("deskstack journal end --entry"):], re.M))
        self.assertLessEqual({"retries", "question", "skills_used", "fallback_reason"}, listed)
        schema = contracts.load_schema("journal")["properties"]
        self.assertLessEqual(listed, set(schema))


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
