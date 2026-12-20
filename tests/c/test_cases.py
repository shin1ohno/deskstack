"""C2: the 50 case files match the schema, the catalogue and the graders that exist."""

import json
import unittest

from tests import REPO_ROOT
from deskstack import contracts
from deskstack.evals import graders, runner

CASES = REPO_ROOT / "evals" / "cases"
CATALOGUE = {c["id"]: c for c in json.loads((REPO_ROOT / "evals" / "catalogue.json").read_text("utf-8"))["cases"]}


def all_cases():
    return [json.loads(p.read_text("utf-8")) for p in sorted(CASES.glob("*.json"))]


class CaseFilesTest(unittest.TestCase):
    def test_fifty_files_valid_against_the_schema(self):
        schema = contracts.load_schema("eval-case")
        cases = all_cases()
        self.assertEqual(len(cases), 50)
        for case in cases:
            self.assertEqual(contracts.validate(case, schema), [], case["id"])

    def test_ids_scope_owner_and_stores_equal_the_catalogue(self):
        cases = {c["id"]: c for c in all_cases()}
        self.assertEqual(set(cases), set(CATALOGUE))
        for case_id, case in cases.items():
            entry = CATALOGUE[case_id]
            self.assertEqual((case["scope"], case["owner"], case["group"], sorted(case["fixtures"]),
                              case["tiers"], case["real_run"]),
                             (entry["scope"], entry["owner"], entry["group"], sorted(entry["fixtures"]),
                              entry["tiers"], entry["real_run"]), case_id)

    def test_later_cases_have_a_reason_and_first_cases_a_driver(self):
        for case in all_cases():
            if case["scope"] == "later":
                self.assertTrue(case.get("later_reason"), case["id"])
            else:
                self.assertIn("driver", case, case["id"])

    def test_each_tier_of_a_first_case_has_a_machine_or_judge_check(self):
        for case in (c for c in all_cases() if c["scope"] == "first"):
            for tier in case["tiers"]:
                checks = [p for p in case["pass"] if runner.check_tier(p) == tier and p["judge"] != "human"]
                self.assertTrue(checks, f"{case['id']} has no {tier} check")
            if "agent" in case["tiers"]:
                self.assertIn("prompt", case.get("agent", {}), case["id"])

    def test_every_named_grader_resolves(self):
        for case in all_cases():
            for check in case["pass"]:
                if check["judge"] == "auto":
                    module, _, name = check["grader"].partition(":")
                    self.assertEqual(module, "deskstack.evals.graders", case["id"])
                    self.assertTrue(callable(getattr(graders, name)), f"{case['id']}: {name}")
                else:
                    self.assertNotIn("grader", check, case["id"])
