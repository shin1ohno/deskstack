"""First run with the harness connector: L1 is offered only while an open run holds a calendar read."""

import contextlib
import io
import json
import os
import re
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.a import HomeTestCase
from deskstack.commands import ingest as ingest_cmd
from deskstack.commands import l1 as l1_cmd
from deskstack.commands import loops as loops_cmd
from deskstack.commands import setup as setup_cmd

SETUP_DOC = REPO_ROOT / "skills" / "secretary" / "references" / "setup.md"
LOOP_DOC = REPO_ROOT / "skills" / "secretary" / "references" / "loop-l1.md"
ORDER = ("loops begin L1", "ingest save", "setup ask", "loops end L1 --failed", "setup approve --loops L1",
         "setup register")


class HarnessCase(HomeTestCase):
    connector = "harness"

    def setUp(self):
        super().setUp()
        for name in ("DESKSTACK_RUN", "DESKSTACK_SOURCES"):
            os.environ.pop(name, None)
        (Path(self.home) / "config.json").write_text(json.dumps({"connector": self.connector}))

    def cli(self, module, *argv, run=None, stdin=""):
        out, env = io.StringIO(), {"DESKSTACK_RUN": str(run)} if run else {}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = module.main(list(argv))
        return code, json.loads(out.getvalue()) if out.getvalue() else None

    def offered(self, run=None):
        return self.cli(setup_cmd, "ask", run=run)[1]["loops"]


class SetupOrderTest(HarnessCase):
    def test_the_documented_order_ends_with_a_registration_draft(self):
        self.assertEqual(self.offered(), [])
        code, begun = self.cli(loops_cmd, "begin", "L1")
        run, call = begun["run"], begun["reads"][0]
        self.assertEqual((code, self.offered(run)), (0, []))
        # The event as setup.md describes it: the call from `reads`, and the answer of the tool.
        event = {"tool_name": call["tool"], "tool_input": call["input"],
                 "tool_response": {"accessRole": "owner", "timeZone": "Asia/Tokyo", "events": []}}
        code, saved = self.cli(ingest_cmd, "save", run=run, stdin=json.dumps(event))
        self.assertEqual((code, saved["batch"]["store"], saved["batch"]["status"]), (0, "calendar", "complete"))
        self.assertEqual(self.offered(run), ["L1"])
        self.assertEqual(self.cli(loops_cmd, "end", "L1", "--failed", run=run)[0], 0)
        code, env = self.cli(setup_cmd, "approve", "--loops", "L1", "--source-ref", "setup")
        self.assertEqual((code, env["approval"]["loops"]), (0, ["L1"]))
        code, drafts = self.cli(setup_cmd, "register")
        self.assertEqual((code, [d["status"] for d in drafts]), (0, ["draft"]))
        self.assertEqual(self.offered(), [])  # the run is over, so its read no longer counts

    def test_both_documents_give_that_order(self):
        for path in (SETUP_DOC, REPO_ROOT / "README.md"):
            text = path.read_text(encoding="utf-8")
            with self.subTest(document=path.name):
                places = [text.find("deskstack " + command) for command in ORDER]
                self.assertNotIn(-1, places)
                self.assertEqual(places, sorted(places))


class NoConnectorTest(HarnessCase):
    connector = None

    def test_the_loop_ends_its_run_after_the_configure_error(self):
        code, begun = self.cli(loops_cmd, "begin", "L1")
        self.assertEqual((code, begun["reads"]), (0, []))
        code, result = self.cli(l1_cmd, "tick", run=begun["run"])
        self.assertEqual((code, sorted(result)), (1, ["configure", "error"]))
        self.assertEqual(self.cli(loops_cmd, "end", "L1", "--failed", run=begun["run"])[1]["state"], "failed")

    def test_the_procedure_covers_both_errors_of_the_tick(self):
        step = re.search(r"^3\. .*?(?=^4\. )", LOOP_DOC.read_text(encoding="utf-8"), re.S | re.M).group()
        for word in ("`missing_sources", "`configure`", "deskstack loops end L1 --failed", "stop"):
            self.assertIn(word, step)
