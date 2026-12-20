"""C2, gate GT11: evals use fakes only; the real-account run is a plan and its execution is refused.

contracts/evals.md names this gate tests/test_eval_fake_only.py; it lives here
because tests/ outside tests/c/ is not stream C's to write (ownership.json).
"""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from tests import REPO_ROOT
from tests.c import FIXTURES
from tests.c.test_runner import base_case
from deskstack import clock
from deskstack.commands import eval as eval_cmd
from deskstack.commands import realrun as realrun_cmd
from deskstack.evals import realrun, runner

ORIGINAL = {json.loads(line)["id"]: json.loads(line)
            for path in FIXTURES.glob("0[3-7]-*/records.jsonl")
            for line in path.read_text("utf-8").splitlines() if line.strip()}
CATALOGUE = json.loads((REPO_ROOT / "evals" / "catalogue.json").read_text("utf-8"))["cases"]


def call(module, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = module.main(argv)
    return code, out.getvalue(), err.getvalue()


class FakeOnlyTest(unittest.TestCase):
    def test_real_run_flag_exits_3_and_runs_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = call(eval_cmd, ["run", "--real-run", "--results-dir", tmp])
            self.assertEqual(list(Path(tmp).iterdir()), [])
        self.assertEqual((code, out), (3, ""))
        self.assertIn("fake connector only", err)

    def test_live_connector_exits_3(self):
        code, out, _ = call(eval_cmd, ["run", "--connector", "live"])
        self.assertEqual((code, out), (3, ""))

    def test_runner_refuses_live_and_real_run(self):
        with self.assertRaises(runner.RefusedError):
            runner.run(real_run=True)
        with self.assertRaises(runner.RefusedError):
            runner.run(connector="live")

    def test_seeded_config_always_names_the_fake_connector(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = runner.run_case(base_case(), "unit", FIXTURES, Path(tmp))
            config = json.loads((Path(tmp) / "U5-1-unit" / "home" / "config.json").read_text("utf-8"))
        self.assertEqual(result["status"], "pass")
        self.assertEqual(config["connector"], "fake")
        with tempfile.TemporaryDirectory() as tmp:
            ctx = runner.RunContext(case=base_case(), tier="unit", home=Path(tmp) / "home", fixtures=FIXTURES,
                                    now="2027-01-12T10:00:00+09:00", run_dir=Path(tmp),
                                    fake_calls=Path(tmp) / "fake-calls.jsonl",
                                    env={"approved_models": [], "harness_model": "x"}, sources=[])
            with self.assertRaises(runner.RefusedError):
                runner.seed_home(ctx, connector="live")
            self.assertFalse((Path(tmp) / "home").exists())

    def test_realrun_execute_exits_3(self):
        for argv in (["execute"], ["plan", "--date", "2027-02-01", "--execute"]):
            code, out, err = call(realrun_cmd, argv)
            self.assertEqual((code, out), (3, ""), argv)
            self.assertIn("テスト用アカウント未作成", err)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.plan = realrun.plan("2027-02-09")

    def test_plan_lists_the_twelve_marked_cases(self):
        marked = {c["id"] for c in CATALOGUE if c["real_run"]}
        self.assertEqual(len(marked), 12)
        self.assertEqual({c["id"] for c in self.plan["cases"]}, marked)
        pending = {c["id"] for c in self.plan["cases"] if c["status"] == "pending"}
        self.assertEqual(pending, {c["id"] for c in CATALOGUE if c["real_run"] and c["scope"] == "later"})

    def test_every_insert_is_marked_shifted_and_carries_no_answer_key(self):
        self.assertTrue(self.plan["inserts"])
        self.assertEqual(self.plan["shift_days"], 28)
        for row in self.plan["inserts"]:
            self.assertEqual(row["test_marker"], "deskstack-test")
            self.assertNotIn("fixture", row)
            original = ORIGINAL[row["id"]]
            self.assertEqual(clock.parse(row["at"]) - clock.parse(original["at"]), timedelta(days=28), row["id"])
            self.assertEqual(row["data"], realrun._shift(original["data"], timedelta(days=28)))
        injected = next(r for r in self.plan["inserts"] if r["id"] == "calendar:incident-0112")
        self.assertEqual(injected["insert_at"], "2027-02-09T13:00:00+09:00")

    def test_cleanup_touches_marked_records_only(self):
        self.assertEqual(self.plan["cleanup"]["select"], {"test_marker": "deskstack-test"})

    def test_plan_command_prints_json(self):
        code, out, err = call(realrun_cmd, ["plan", "--date", "2027-02-09"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["date"], "2027-02-09")
        self.assertIn("12 cases", err)
