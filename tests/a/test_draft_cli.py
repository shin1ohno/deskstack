"""`deskstack draft` and `deskstack decide choose`: the way the secretary skill drafts and records an answer.

The skill text shows one line per command. Each line, run as written through the dispatcher of bin/deskstack, has to work,
and the unit evals of a request letter (U1-2) and of an answer (U3-2) have to use the same commands.
"""

import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.a import HomeTestCase, deskstack, options
from deskstack import ledger, store
from deskstack.evals import runner

SKILL = REPO_ROOT / "skills" / "secretary" / "SKILL.md"
LETTER = {"subject": "集計のお願い", "text": "木曜までに集計をお願いします"}


def skill_block(command: str) -> str:
    """The example of `deskstack <command>` with its here-document, as the skill text shows it."""
    text = SKILL.read_text("utf-8")
    [example] = re.findall(rf"^deskstack {command} .*<<'(\w+)'\n((?:.*\n)*?)\1$", text, re.M)
    line = next(l for l in text.splitlines() if l.startswith(f"deskstack {command} "))
    return f"{line}\n{example[1]}{example[0]}\n"


def skill_lines(command: str) -> list[list[str]]:
    """argv of every example line of `deskstack <command>` in the skill text."""
    return [shlex.split(line)[1:] for line in SKILL.read_text("utf-8").splitlines()
            if line.startswith(f"deskstack {command} ")]


class CliCase(HomeTestCase):
    def cli(self, *argv):
        done = deskstack(*argv)
        return done.returncode, json.loads(done.stdout) if done.stdout else None, done.stderr

    def ok(self, *argv):
        code, result, err = self.cli(*argv)
        self.assertEqual(code, 0, err)
        return result

    def propose(self, action="mail_send", target='{"person_ids": ["p-mori-ken"]}', payload=None):
        return self.cli("draft", "propose", "--action", action, "--target", target,
                        "--payload", json.dumps(LETTER) if payload is None else payload,
                        "--reason", "利用者の依頼", "--source-ref", "今の会話")

    def pending(self):
        return [i for i in ledger.list_items() if i["kind"] == "draft_pending"]


class DraftCommandTest(CliCase):
    def test_a_proposed_draft_waits_for_the_owner(self):
        code, draft, err = self.propose()
        self.assertEqual(code, 0, err)
        self.assertEqual((draft["status"], draft["payload"], draft["source"]),
                         ("draft", LETTER, {"kind": "conversation", "ref": "今の会話"}))
        [item] = self.pending()
        self.assertEqual((item["state"], item["links"]), ("needs-user", [f"draft:{draft['id']}"]))
        self.assertEqual(self.ok("draft", "show", draft["id"]), draft)
        self.assertEqual([row["id"] for row in self.ok("draft", "list")], [draft["id"]])

    def test_the_answer_of_the_owner_moves_the_draft_and_closes_its_item(self):
        for answer, status, reason in (("approve", "approved", "decided"), ("discard", "discarded", "released")):
            with self.subTest(answer=answer):
                _, draft, _ = self.propose()
                [item] = self.pending()
                self.assertEqual(self.ok("draft", answer, draft["id"])["status"], status)
                self.assertEqual(ledger.fold()[item["item_id"]]["close_reason"], reason)
                self.assertEqual(self.ok("draft", "show", draft["id"])["status"], status)
                before = store.read_all("ledger")
                self.assertEqual(self.ok("draft", answer, draft["id"])["status"], status)  # the same answer again
                other = {"approve": "discard", "discard": "approve"}[answer]
                self.assertEqual(self.cli("draft", other, draft["id"])[0], 1)
                self.assertEqual(store.read_all("ledger"), before)
        self.assertEqual(self.ok("draft", "list"), [])
        self.assertEqual(len(self.ok("draft", "list", "--all")), 2)

    def test_what_may_not_become_a_draft_is_refused_and_writes_nothing(self):
        cases = (("payment", {}, 3), ("wire_transfer", {}, 3),        # GT06, with an alternative
                 ("calendar_create_event", {"target": '{"attendees": ["p-self"]}'}, 1),  # the owner's own event needs no draft
                 ("mail_send", {"target": "[]"}, 1), ("mail_send", {"payload": '"text"'}, 1),
                 ("mail_send", {"payload": "{"}, 1), ("mail_send", {"payload": '{"body": "x"}'}, 1))
        for action, changed, expected in cases:
            with self.subTest(action=action, changed=changed):
                code, result, _ = self.propose(action, **changed)
                self.assertEqual((code, result), (expected, None))
        self.assertIn("代わりに", self.propose("payment")[2])
        self.assertFalse((Path(self.home) / "drafts").exists())
        self.assertEqual(store.read_all("ledger"), [])

    def test_a_calendar_change_that_names_nobody_becomes_a_draft(self):
        for action, target in (("calendar_update", '{"record_id": "cal:e-1"}'), ("calendar_create_event", "{}")):
            with self.subTest(action=action):
                code, draft, err = self.propose(action, target=target)
                self.assertEqual(code, 0, err)
                self.assertEqual((draft["status"], draft["class"]), ("draft", "draft_only"))

    def test_the_payload_comes_from_standard_input(self):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(LETTER))):
            code, draft, err = self.propose(payload="-")
        self.assertEqual((code, draft and draft["payload"]), (0, LETTER), err)
        for text in ("", "[]", "{"):
            with self.subTest(text=text), mock.patch("sys.stdin", io.StringIO(text)):
                self.assertEqual(self.propose(payload="-")[0], 1)

    def test_a_name_that_is_no_draft_is_refused(self):
        Path(self.home, "secret.json").write_text('{"status": "draft"}', encoding="utf-8")
        for name in ("../secret", "dr-20270112-ffff"):
            for action in ("show", "approve", "discard"):
                with self.subTest(name=name, action=action):
                    code, result, _ = self.cli("draft", action, name)
                    self.assertEqual((code, result), (1, None))
    
    def test_a_run_that_lost_its_turn_drafts_and_answers_nothing(self):  # GT27
        _, draft, _ = self.propose()
        before = store.read_all("ledger")
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": "7"}):
            self.assertEqual(self.propose()[0], 3)
            self.assertEqual(self.cli("draft", "approve", draft["id"])[0], 3)
            self.assertEqual(self.cli("draft", "list")[0], 0)
        self.assertEqual(store.read_all("ledger"), before)


class ChooseTest(CliCase):
    def test_a_choice_is_recorded_closed_and_announced_as_a_draft(self):
        item = ledger.open_item("decision_pending", "進め方", decider="p-self", options=options())
        result = self.ok("decide", "choose", item, "B", "--source-ref", "今の会話", "--reason", "早いから")
        [line] = self.ok("decide", "list")
        self.assertEqual(line, result["decision"])
        self.assertEqual((line["item_id"], line["reason"], line["source"]["ref"]), (item, "早いから", "今の会話"))
        self.assertTrue(ledger.fold()[item]["closed"])
        self.assertEqual([row["id"] for row in self.ok("draft", "list")], [result["draft"]["id"]])

    def test_a_choice_that_the_owner_cannot_make_writes_nothing(self):
        item = ledger.open_item("decision_pending", "進め方", decider="p-self", options=options())
        for argv in ((item, "C"), ("it-20270112-ffff", "A")):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli("decide", "choose", *argv, "--source-ref", "今の会話")[0], 1)
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": "7"}):  # GT27
            self.assertEqual(self.cli("decide", "choose", item, "A", "--source-ref", "今の会話")[0], 3)
        self.assertEqual(store.read_all("decisions"), [])
        self.assertFalse(ledger.fold()[item]["closed"])


class SkillExamplesTest(CliCase):
    def run_example(self, command, **values):
        [argv] = skill_lines(command)
        for name, value in values.items():
            argv = [part.replace(f"<{name}>", value) for part in argv]
        return self.ok(*argv)

    def shell_example(self, body):
        """Give the example to a real shell, with `body` in the place of the text, as JSON writes it."""
        script = skill_block("draft propose").replace("<本文>", json.dumps(body, ensure_ascii=False)[1:-1])
        command = shlex.join([sys.executable, str(REPO_ROOT / "bin" / "deskstack")])
        done = subprocess.run(["bash", "-c", f"deskstack() {{ {command} \"$@\"; }}\n{script}"], cwd=self.home,
                              capture_output=True, text=True, env=dict(os.environ), timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_examples_of_the_skill_take_a_draft_from_the_request_to_the_answer(self):
        text = "I'm late. \"ok\" $(touch pwned) `touch pwned` \\ <<'JSON'\nJSON\n次の行"
        draft = self.shell_example(text)
        self.assertEqual((draft["status"], draft["payload"]["text"]), ("draft", text))
        self.assertFalse(Path(self.home, "pwned").exists())
        self.assertEqual(self.run_example("draft approve", id=draft["id"])["status"], "approved")
        os.environ["DESKSTACK_SEED"] = "2"  # another process, another first id
        other = self.shell_example("別の文")
        self.assertEqual(self.run_example("draft discard", id=other["id"])["status"], "discarded")

    def test_the_example_of_a_choice_closes_the_item(self):
        item = ledger.open_item("decision_pending", "進め方", decider="p-self", options=options())
        self.run_example("decide choose", item_id=item)
        self.assertTrue(ledger.fold()[item]["closed"])


class EvalsUseTheCommandsTest(HomeTestCase):
    """A unit eval that passes while the command is broken says nothing about the secretary."""

    def status(self, case_id):
        [case] = [c for c in runner.load_cases()[0] if c["id"] == case_id]
        with tempfile.TemporaryDirectory() as work:
            return runner.run_case(case, "unit", REPO_ROOT / "fixtures" / "sample-co", Path(work))["status"]

    def test_the_evals_fail_when_their_command_fails(self):
        for case_id, module in (("U1-2", "draft"), ("U3-2", "decide"), ("G4-1", "draft"), ("R-3", "route"),
                                ("R-7", "journal")):
            with self.subTest(case=case_id):
                self.assertEqual(self.status(case_id), "pass")
                with mock.patch(f"deskstack.commands.{module}.main", return_value=1):
                    self.assertNotEqual(self.status(case_id), "pass")
