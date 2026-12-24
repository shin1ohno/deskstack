"""First run with the harness connector: L1 is offered before any run, and one approval registers the timer."""

import contextlib
import io
import json
import os
import re
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.a import HomeTestCase, fake_os
from deskstack.commands import l1 as l1_cmd
from deskstack.commands import loops as loops_cmd
from deskstack.commands import setup as setup_cmd

SETUP_DOC = REPO_ROOT / "skills" / "secretary" / "references" / "setup.md"
LOOP_DOC = REPO_ROOT / "skills" / "secretary" / "references" / "loop-l1.md"
ORDER = ("setup ask", "setup approve --source-ref", "setup register")


class HarnessCase(HomeTestCase):
    connector = "harness"

    def setUp(self):
        super().setUp()
        for name in ("DESKSTACK_RUN", "DESKSTACK_SOURCES"):
            os.environ.pop(name, None)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "owner"  # `loops begin` binds the run to it
        (Path(self.home) / "config.json").write_text(json.dumps({"connector": self.connector}))

    def cli(self, module, *argv, run=None):
        out, env = io.StringIO(), {"DESKSTACK_RUN": str(run)} if run else {}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = module.main(list(argv))
        return code, json.loads(out.getvalue()) if out.getvalue() else None


class SetupOrderTest(HarnessCase):
    def test_the_documented_order_ends_with_one_registered_timer(self):
        timers = fake_os.replace_for(self)
        code, asked = self.cli(setup_cmd, "ask")
        self.assertEqual((code, asked["loops"], asked["missing"]), (0, ["L1"], {}))
        self.assertNotIn("configure", asked)
        self.assertEqual((self.cli(setup_cmd, "register")[0], timers.changes), (3, 0))  # GT16
        code, env = self.cli(setup_cmd, "approve", "--source-ref", "setup")
        self.assertEqual((code, env["approval"]["loops"]), (0, ["L1"]))
        code, registered = self.cli(setup_cmd, "register")
        self.assertEqual((code, registered["loops"], len(timers.active)), (0, ["L1"], 1))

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
