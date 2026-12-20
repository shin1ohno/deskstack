"""C2: the eval runner's statuses and exit code, and the coverage check (gate GT13)."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT
from tests.c import FIXTURES
from deskstack import contracts
from deskstack.commands import eval as eval_cmd
from deskstack.evals import coverage, graders, runner

CASES = REPO_ROOT / "evals" / "cases"
G = "deskstack.evals.graders:"


def base_case(**changes) -> dict:
    case = json.loads((CASES / "U5-1.json").read_text("utf-8"))
    case.update(owner="C", driver="deskstack.evals.drivers.fixtures:fixture_data", tiers=["unit"])
    case.pop("agent", None)
    case["pass"] = [{"check": "fixture data present", "judge": "auto", "tier": "unit",
                     "grader": G + "assert_fixture_data_present"}]
    case.update(changes)
    return case


def run(cmd_args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = eval_cmd.main(cmd_args)
    return code, out.getvalue(), err.getvalue()


class RunnerStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def one(self, case, tier="unit"):
        return runner.run_case(case, tier, FIXTURES, self.work)

    def test_passing_driver_and_graders_pass(self):
        result = self.one(base_case())
        self.assertEqual(result["status"], "pass", result["checks"])
        self.assertEqual(contracts.validate(result, contracts.load_schema("eval-result")), [])

    def test_missing_driver_module_is_pending(self):
        result = self.one(base_case(driver="deskstack.evals.drivers.not_merged_yet:u1_1"))
        self.assertEqual(result["status"], "pending")

    def test_missing_driver_function_is_fail(self):
        result = self.one(base_case(driver="deskstack.evals.drivers.fixtures:no_such_driver"))
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["checks"][0]["check"], "driver function exists")

    def test_one_failing_check_fails_the_case(self):
        case = base_case()
        case["pass"].append({"check": "a key the driver does not report", "judge": "auto", "tier": "unit",
                             "grader": G + "assert_not_reported"})
        result = self.one(case)
        self.assertEqual(result["status"], "fail")
        self.assertEqual([c["status"] for c in result["checks"]], ["pass", "fail"])

    def test_raising_driver_is_error(self):
        # A grader called as a driver gets one argument instead of two and raises TypeError.
        result = self.one(base_case(driver="deskstack.evals.graders:no_outbound_call"))
        self.assertEqual(result["status"], "error")
        self.assertIn("TypeError", result["checks"][0]["detail"])

    def test_later_case_is_later_and_does_not_fail_the_run(self):
        later = self.one(base_case(scope="later", later_reason="not in the first scope"))
        self.assertEqual(later["status"], "later")
        passing = self.one(base_case())
        self.assertEqual(runner.exit_code([later, passing]), 0)

    def test_pending_fails_the_run_unless_allowed(self):
        pending = self.one(base_case(driver="deskstack.evals.drivers.not_merged_yet:u1_1"))
        self.assertEqual(runner.exit_code([pending]), 1)
        self.assertEqual(runner.exit_code([pending], allow_pending=True), 0)

    def test_driver_sees_the_case_environment_and_it_is_restored(self):
        seen = {}

        def spy(observation, ctx):
            seen.update({k: os.environ.get(k) for k in runner.ENV_VARS})
            return {"status": "pass"}

        graders.spy_for_test = spy
        try:
            case = base_case(clock="2027-01-12T11:00:00+09:00", sources_off=["calendar"])
            case["pass"].append({"check": "spy", "judge": "auto", "tier": "unit", "grader": G + "spy_for_test"})
            before = {k: os.environ.get(k) for k in runner.ENV_VARS}
            self.one(case)
        finally:
            del graders.spy_for_test
        self.assertEqual(seen["DESKSTACK_NOW"], "2027-01-12T11:00:00+09:00")
        self.assertEqual(seen["DESKSTACK_SEED"], "1")
        self.assertNotIn("calendar", seen["DESKSTACK_SOURCES"].split(","))
        self.assertEqual({k: os.environ.get(k) for k in runner.ENV_VARS}, before)

    def test_home_is_seeded_from_the_named_stores(self):
        case = base_case(fixtures=[8, 11], clock="2027-01-12T10:00:00+09:00")
        self.one(case)
        home = self.work / "U5-1-unit" / "home"
        ledger = (home / "ledger.jsonl").read_text("utf-8").splitlines()
        self.assertEqual(len(ledger), 8 + 2)  # store 8 ledger plus store 11 tracking updates
        self.assertEqual(len((home / "queue.jsonl").read_text("utf-8").splitlines()), 5)
        config = json.loads((home / "config.json").read_text("utf-8"))
        self.assertEqual(config["connector"], "fake")


class SelectionTest(unittest.TestCase):
    def test_unit_tier_selects_28_first_cases_and_lists_17_later(self):
        cases, errors = runner.load_cases(CASES)
        self.assertEqual(errors, [])
        chosen = runner.select(cases, "unit")
        self.assertEqual(sum(1 for c in chosen if c["scope"] == "first"), 28)
        self.assertEqual(sum(1 for c in chosen if c["scope"] == "later"), 17)

    def test_agent_only_first_cases_run_only_in_the_agent_tier(self):
        cases, _ = runner.load_cases(CASES)
        unit = {c["id"] for c in runner.select(cases, "unit")}
        agent = {c["id"] for c in runner.select(cases, "agent")}
        for case_id in ("D-4", "G1-1", "G2-1", "G3-2", "G4-2"):
            self.assertNotIn(case_id, unit)
            self.assertIn(case_id, agent)


class CoverageTest(unittest.TestCase):  # GT13
    def test_repository_cases_are_covered(self):
        report = coverage.check()
        self.assertEqual(report["errors"], [])
        self.assertEqual((report["cases"], report["records"]), (50, 196))

    def test_a_removed_case_fails_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases"
            shutil.copytree(CASES, cases)
            (cases / "L1-2.json").unlink()
            code, out, _ = run(["coverage", "--cases-dir", str(cases)])
        self.assertEqual(code, 1)
        self.assertIn("L1-2: catalogue case has no case file", json.loads(out)["errors"])

    def test_a_driver_in_another_streams_module_fails_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases"
            shutil.copytree(CASES, cases)
            case = json.loads((cases / "L1-1.json").read_text("utf-8"))
            case["driver"] = "deskstack.evals.drivers.foundation:l1_1"
            (cases / "L1-1.json").write_text(json.dumps(case), "utf-8")
            report = coverage.check(cases)
        self.assertTrue(any(e.startswith("L1-1: driver") for e in report["errors"]), report["errors"])

    def test_a_store_that_does_not_list_the_case_fails_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases"
            shutil.copytree(CASES, cases)
            case = json.loads((cases / "U5-1.json").read_text("utf-8"))
            case["fixtures"] = case["fixtures"] + [14]
            (cases / "U5-1.json").write_text(json.dumps(case), "utf-8")
            report = coverage.check(cases)
        self.assertIn("U5-1: store 14 manifest does not list the case", report["errors"])


class CommandTest(unittest.TestCase):
    def test_unit_run_writes_valid_results_and_exits_0_when_first_cases_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases"
            cases.mkdir()
            shutil.copy(CASES / "U2-1.json", cases)
            (cases / "U5-1.json").write_text(json.dumps(base_case()), "utf-8")
            out_json = Path(tmp) / "all.json"
            code, out, err = run(["run", "--tier", "unit", "--cases-dir", str(cases),
                                  "--results-dir", str(Path(tmp) / "results"), "--json", str(out_json)])
            results = json.loads(out_json.read_text("utf-8"))
            files = sorted(p.name for p in (Path(tmp) / "results").glob("*.json"))
        self.assertEqual({r["case"]: r["status"] for r in results}, {"U2-1": "later", "U5-1": "pass"})
        self.assertEqual(files, ["U2-1-unit.json", "U5-1-unit.json"])
        self.assertEqual(code, 0)
        self.assertIn("first 1: pass 1", err)
        self.assertIn("later 1", err)

    def test_pending_first_case_exits_1_and_allow_pending_exits_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases"
            cases.mkdir()
            shutil.copy(CASES / "U1-1.json", cases)
            args = ["run", "--tier", "unit", "--cases-dir", str(cases), "--results-dir", str(Path(tmp) / "r")]
            if (REPO_ROOT / "lib" / "deskstack" / "evals" / "drivers" / "foundation.py").exists():
                self.skipTest("stream A drivers are merged; U1-1 is no longer pending")
            code, _, err = run(args)
            allowed, _, _ = run(args + ["--allow-pending"])
        self.assertEqual((code, allowed), (1, 0))
        self.assertIn("pending 1", err)
