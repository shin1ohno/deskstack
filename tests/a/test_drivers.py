"""Stream A eval drivers run end to end through the runner on the sample-co fixtures."""

import json
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT
from deskstack.evals import runner

FIXTURES = Path(REPO_ROOT) / "fixtures" / "sample-co"
# G3-1 waits on a fixture change owned by stream C: in the claude-only
# environment the first choice for structure is approved, so no fallback
# happens. Decided: C adds an environment without that model (docs/foundation.md).
OPEN_QUESTION = {"G3-1"}


def a_cases():
    cases, errors = runner.load_cases()
    assert not errors, errors
    return [c for c in cases if c.get("owner") == "A" and "unit" in c["tiers"] and c["scope"] == "first"]


class DriverTest(unittest.TestCase):
    def test_a_unit_cases_pass(self):
        cases = a_cases()
        self.assertGreaterEqual(len(cases), 23)
        failed = {}
        with tempfile.TemporaryDirectory() as work:
            for case in cases:
                result = runner.run_case(case, "unit", FIXTURES, Path(work))
                if result["status"] != "pass" and case["id"] not in OPEN_QUESTION:
                    failed[case["id"]] = [c for c in result["checks"] if c["status"] != "pass"]
        self.assertEqual(failed, {}, json.dumps(failed, ensure_ascii=False)[:2000])

    def test_every_a_case_has_a_driver_function(self):
        from deskstack.evals.drivers import foundation
        cases, _ = runner.load_cases()
        for case in cases:
            if case.get("owner") == "A":
                name = case["driver"].split(":")[1]
                self.assertTrue(callable(getattr(foundation, name, None)), name)


if __name__ == "__main__":
    unittest.main()
